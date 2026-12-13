# 명시적인 조회는 저장값을 사용하고 나머지 의미 해석 경로는 유지하는지 검사한다.
from copy import deepcopy
from hashlib import sha256
from unittest.mock import Mock, patch

import pytest

from core.action_routing import command_for
from core.planning_schema import PendingInput, Question, Target
from core.read_queries import _direct_collection_spec, read_message, stored_read_spec
from core.request_planning import RequestAction, RequestPlan, RequestReview, plan_request_actions
from tests.test_step1_read_correctness import REPLAY, recorded_project
from tests.test_v1866_regression import incident_state, cell


# Actual query wording from the diagnostic logs is retained only in tests.
CASES = [
    ('현재 출시 범위에 포함된 주요 기능을 전부 알려줘.', 'features'),
    ('모든 주요 기능의 완료 기준을 기능별로 정리해 줘.', 'criteria'),
    ('조건부 필수 데이터 항목과 각각의 필수 조건을 알려줘.', 'conditional'),
    ('현재 정의된 모든 데이터 항목의 이름, 출처, 형식, 필수 여부를 알려줘.', 'data'),
    ('아직 확정되지 않은 사항이 뭐야?', 'undecided'),
]
COMPOUND = '확정된 기술 스택과 데이터 보관 및 삭제 정책을 알려줘.'


@pytest.mark.parametrize('text,name', CASES, ids=[name for _, name in CASES])
def test_recorded_queries_use_same_output_and_no_writes(recorded_project, text, name):
    template, state = recorded_project
    before = state.model_dump(mode='json')
    spec = stored_read_spec(template, state, text)
    assert spec is not None
    assert command_for(text) in (None, '@read')
    actual, status = read_message(template, state, text, spec=spec)
    case = next(c for c in REPLAY['cases'] if c['name'] == name)
    action, = case['actions']
    expected, expected_status = read_message(template, state, action['text'], spec=action['query'])
    assert status == expected_status == 'success'
    assert actual == expected
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('text,expected', [
    ('출시 대상인 모든 기능을 보여주세요.', {'kind': 'features', 'included_only': True}),
    ('지금 출시 범위에 포함된 기능을 알려줘.', {'kind': 'features', 'included_only': True}),
    ('각 기능의 인수 조건을 각각 설명해 줘.', {'kind': 'criteria'}),
    ('전체 주요 기능 완료 조건을 기능별로 확인해 주세요.', {'kind': 'criteria'}),
    ('모든 데이터 항목의 이름과 출처와 형식과 필수 여부를 알려줘.', {'kind': 'target', 'ref': 'data_rules.fields'}),
    ('전체 데이터 필드의 필수성, 명칭, 정보 출처 및 형식과 구조를 알려주세요.', {'kind': 'target', 'ref': 'data_rules.fields'}),
    ('각 데이터 항목의 출처, 형식, 항목명, 필수 여부를 모두 보여줘.', {'kind': 'target', 'ref': 'data_rules.fields'}),
])
def test_collection_grammar_generalizes_to_other_saved_project(text, expected):
    template, state = incident_state()
    before = state.model_dump(mode='json')
    assert _direct_collection_spec(state, text) == expected
    assert stored_read_spec(template, state, text) == expected
    assert command_for(text) in (None, '@read')
    out, status = read_message(template, state, text, spec=expected)
    assert out and status == 'success'
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('text', [
    COMPOUND,
    '모든 기능의 완료 기준과 보관 정책을 보여줘.',
    '출시 대상인 기능을 보여주고 기술 스택도 알려줘.',
    '출시 대상인 기능을 삭제하고 전체 기능을 알려줘.',
    '모든 데이터 항목의 이름, 출처, 형식, 필수 여부, 기술 스택을 알려줘.',
    '모든 데이터 항목의 이름, 출처, 형식, 필수 여부만 알려줘.',
    '모든 데이터 항목의 이름, 출처, 형식, 출처를 알려줘.',
    '모든 데이터 항목의 이름, 출처, 형식, 접근 권한을 알려줘.',
    '모든 데이터 항목의 이름과 필수 여부를 알려줘.',
    '모든 데이터 항목의 이름, 출처, 형식, 필수 여부를 변경해 줘.',
    '모든 기능의 완료 기준을 기능별로 정리해 줘.\n보관 기간은 30일로 바꿔줘.',
    'Q0001: 모든 기능의 완료 기준을 알려줘.',
    '/edit 모든 기능의 완료 기준을 알려줘.',
    '사용자는 모든 데이터 항목의 이름, 출처, 형식, 필수 여부를 알려줘.',
    '특정 기술자가 사용하는 데이터 항목의 이름, 출처, 형식, 필수 여부를 알려줘.',
    '이번에 제외하기로 한 기능들을 알려 줄래?',
    '모든 데이터 항목의 이름, 출처, 형식, 필수 여부를 알려줘. 그리고 삭제 정책도 보여줘.',
    '출시 범위에 포함될 기능을 추천해 줘.',
])
def test_new_path_does_not_intercept_other_intents(recorded_project, text):
    _, state = recorded_project
    before = state.model_dump(mode='json')
    assert _direct_collection_spec(state, text) is None
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('blocker', ['question', 'pending_input', 'declaration', 'answer_note', 'assessment', 'unverified', 'failed', 'initial_pending', 'initial_failed', 'initial_not_started', 'empty'])
def test_new_path_respects_existing_state_gates(recorded_project, blocker):
    _, state = recorded_project
    if blocker == 'question':
        state.questions.append(Question(id='Q0099', kind='clarify', target=Target(path='user_experience.flow')))
    elif blocker == 'pending_input':
        state.input_requests.append(PendingInput(id='I0001', text='변경 요청', digest=sha256('변경 요청'.encode()).hexdigest(), reason='미처리'))
    elif blocker == 'declaration':
        state.pending_declarations.append('아직 검토하지 않은 입력')
    elif blocker == 'answer_note':
        state.pending_answer_notes.append({'text': '검토 전 답변'})
    elif blocker == 'assessment':
        state.assessment_pending = True
    elif blocker in ('unverified', 'failed'):
        state.source_review_status = 'unreviewed' if blocker == 'unverified' else 'failed'
    elif blocker.startswith('initial_'):
        state.initial_input_status = 'accepted'
        state.initial_analysis_status = blocker.removeprefix('initial_')
    else:
        state.cells.clear()
    before = state.model_dump(mode='json')
    for text, name in CASES:
        if name in ('features', 'criteria', 'data'):
            assert _direct_collection_spec(state, text) is None
    assert state.model_dump(mode='json') == before


def test_included_only_does_not_show_excluded_or_unknown_features(recorded_project):
    template, state = recorded_project
    rows = [rid for rid, row in state.rows.items() if row.path == 'release_scope.features']
    path = 'release_scope.features.included_in_release@'
    state.cells[path + rows[0]] = cell(False)
    state.cells.pop(path + rows[1])
    document = template.export(state)
    features = document['release_scope']['features']
    before = state.model_dump(mode='json')
    query = '출시 대상인 전체 기능을 보여줘.'
    result, status = read_message(template, state, query, spec=stored_read_spec(template, state, query))
    assert status == 'success'
    assert result.count('(출시 포함)') == sum(f['included_in_release'] is True for f in features)
    for feature in features:
        assert (f"\n{feature['name']} (" in result) == (feature['included_in_release'] is True)
    assert state.model_dump(mode='json') == before
    for rid in rows:
        state.cells[path + rid] = cell(False)
    assert read_message(template, state, query, spec=stored_read_spec(template, state, query)) == ('출시 포함으로 확정된 기능이 없어요.', 'success')


def test_compound_still_has_full_independent_review(recorded_project):
    from types import SimpleNamespace
    template, state = recorded_project
    doc = template.export(state)
    before = state.model_dump(mode='json')
    assert stored_read_spec(template, state, COMPOUND) is None
    plan = RequestPlan(actions=[
        RequestAction(action='read', source_text='확정된 기술 스택', query_kind='target', subject='release_scope.tech_stack'),
        RequestAction(action='read', source_text='데이터 보관 및 삭제 정책', query_kind='target', subject='data_rules.storage_and_management'),
    ])
    def review(payload):
        assert payload['requirements'] == doc
        assert payload['source_text'] == COMPOUND
        assert payload['plan'] == plan.model_dump(mode='json')
        return RequestReview(valid=True, issues=[], reviewed_action_indices=[0, 1])
    processor = SimpleNamespace(template=template, plan_request=Mock(return_value=plan), review_request=Mock(side_effect=review))
    actual = plan_request_actions(processor, state, COMPOUND)
    assert [a['query'] for a in actual] == [{'kind':'target','ref':'release_scope.tech_stack'}, {'kind':'target','ref':'data_rules.storage_and_management'}]
    processor.plan_request.assert_called_once()
    processor.review_request.assert_called_once()
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('text,name', CASES, ids=[name for _, name in CASES])
def test_real_managed_graph_uses_no_model_and_preserves_files(tmp_path, recorded_project, text, name):
    pytest.importorskip('langgraph.graph')
    from main import Project
    from planning_agent import build_processor
    template, state = recorded_project
    model = Mock(side_effect=AssertionError('stored collection must not call model'))
    processor = build_processor(template, model, plan_turn=model, review_turn=model, assess=model, suggest=model,
                                require_semantic_audits=False, require_quality_audits=False)
    processor.plan_request = Mock(side_effect=AssertionError('must not plan locally resolved read'))
    processor.review_request = Mock(side_effect=AssertionError('must not review locally resolved read'))
    project = Project(tmp_path, 'STEP2_COLLECTION', template, processor, diagnostics=True)
    project._commit(state, '기존 원문')
    before = {p: p.read_bytes() for p in (project.state_path, project.output_path, project.rules_path)}
    expected, _ = read_message(template, state, text, spec=stored_read_spec(template, state, text))
    result = project.chat(text)
    assert len(result['actions']) == 1 and result['actions'][0]['status'] == 'success'
    assert expected.strip() in result['message']
    assert all(p.read_bytes() == value for p, value in before.items())
    processor.plan_request.assert_not_called()
    processor.review_request.assert_not_called()
    model.assert_not_called()
