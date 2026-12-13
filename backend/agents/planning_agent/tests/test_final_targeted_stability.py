"""운영 진단에서 확인된 조회와 잘못된 ID 삭제를 공통 상태에서 재현한다."""

import pytest

from core.read_queries import read_message, stored_read_spec
from core.planning_logic import Source, TurnResult
from core.planning_schema import Row, Target, TurnOperation, TurnRepair
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from planning_graph import missing_feature_delete
from tests.test_v1866_regression import incident_state
from tests.test_v1867_regression import ready_project
from tests.test_v1862_regression import cell
from updates.release_dependencies import reconcile_release_feature_count
from updates.answer_flow import _valid_question_target


@pytest.mark.parametrize('area,choice', [
    ('프론트엔드', 'React'),
    ('백엔드', 'Spring Boot'),
    ('데이터베이스', 'PostgreSQL'),
    ('인증', 'Spring Security'),
])
def test_individual_technology_reads_saved_area_without_a_model(area, choice):
    template, state = incident_state()
    before = state.model_dump(mode='json')
    text = f'{area} 기술 스택 보여줘.'
    spec = stored_read_spec(template, state, text)
    assert spec and spec['kind'] == 'target'
    message, status = read_message(template, state, text, spec=spec)
    assert status == 'success' and choice in message
    assert state.model_dump(mode='json') == before


def test_technology_area_spelling_and_new_area():
    template, state = incident_state()
    assert stored_read_spec(template, state, '프론트 엔드 기술 스택 알려줘.')['kind'] == 'target'
    assert stored_read_spec(template, state, '인증·인가 기술 스택 알려줘.') is None
    assert stored_read_spec(template, state, '전체 기술 스택 알려줘.') is None
    assert stored_read_spec(template, state, '기술 스택을 Vue.js로 변경해 줘.') is None
    row_id = next(rid for rid, row in state.rows.items()
                  if row.path == 'release_scope.tech_stack'
                  and state.cells[f'release_scope.tech_stack.area@{rid}'].value == '인증')
    state.cells[f'release_scope.tech_stack.area@{row_id}'] = cell('UI 디자인 시스템')
    query = 'UI 디자인 시스템 기술 스택 알려줘.'
    spec = stored_read_spec(template, state, query)
    assert spec and spec['kind'] == 'target'
    assert 'Spring Security' in read_message(template, state, query, spec=spec)[0]


def test_missing_feature_delete_is_narrow_and_keeps_approved_document(tmp_path):
    project, model = ready_project(tmp_path)
    state = project.read()
    state.initial_analysis_status = 'completed'
    project._commit(state, None)
    before = project.state_path.read_bytes()
    from document.document_flow import document_paths
    _, _, review_path = document_paths(project.output_path)
    review_before = review_path.read_bytes()
    outcome = project.chat('FEAT-999 기능을 삭제해 줘.')
    assert 'FEAT-999' in outcome['message'] and '찾지 못했어요' in outcome['message']
    assert project.state_path.read_bytes() == before
    assert review_path.read_bytes() == review_before
    assert not project.read().input_requests
    model.assert_not_called()


def test_existing_or_compound_feature_delete_uses_existing_path():
    _, state = incident_state()
    state.initial_analysis_status = 'completed'
    assert missing_feature_delete(state, 'FEAT-001 기능을 삭제해 줘.') is None
    assert missing_feature_delete(state, 'FEAT-999 기능을 삭제해 줘.') == 'FEAT-999'
    assert missing_feature_delete(state, '기능 FEAT-999 삭제 부탁해요.') == 'FEAT-999'
    assert missing_feature_delete(state, 'FEAT-999 기능을 삭제하고 다른 기능을 수정해 줘.') is None
    assert missing_feature_delete(state, 'FEAT-999 기능을 삭제할 때 안내 문구도 변경해 줘.') is None


def test_explicit_total_feature_and_criteria_counts_follow_added_feature():
    _, before = incident_state()
    old_count = sum(row.path == 'release_scope.features' for row in before.rows.values())
    old_criteria = sum(len(value.value) for key, value in before.cells.items()
                       if key.startswith('release_scope.features.done_criteria@'))
    before.rows['R9998'] = Row(path='release_plan.milestones', label='출시')
    key = 'release_plan.milestones.completion_criteria@R9998'
    before.cells[key] = cell(f'출시 포함 기능 {old_count}개와 완료 기준 {old_criteria}개, 권한 테스트를 통과한다.')
    result = TurnResult(state=before.model_copy(deep=True))
    result.state.rows['R9999'] = Row(path='release_scope.features', label='새 기능')
    result.state.public_ids['R9999'] = 'FEAT-999'
    result.state.cells['release_scope.features.name@R9999'] = cell('새 기능')
    result.state.cells['release_scope.features.included_in_release@R9999'] = cell(True)
    result.state.cells['release_scope.features.done_criteria@R9999'] = cell(['기준 하나', '기준 둘'])
    source = Source('새 기능을 출시 범위에 추가해 줘.')
    plan = type('Plan', (), {'operations': [TurnOperation(
        action='record', path='release_scope.features.name', item='R9999', value='새 기능',
        quotes=['새 기능을 출시 범위에 추가해 줘.'])]})()
    actions = reconcile_release_feature_count(before, result, plan, source, 0, len(source.text))
    assert len(actions) == 1
    assert result.state.cells[key].value == (
        f'출시 포함 기능 {old_count + 1}개와 완료 기준 {old_criteria + 2}개, 권한 테스트를 통과한다.')
    assert before.cells[key].value.endswith(f'{old_criteria}개, 권한 테스트를 통과한다.')


def test_partial_or_inaccurate_counts_are_not_rewritten():
    _, before = incident_state()
    before.rows['R9998'] = Row(path='release_plan.milestones', label='출시')
    key = 'release_plan.milestones.completion_criteria@R9998'
    before.cells[key] = cell('출시 포함 기능 3개와 완료 기준 4개, 테스트 계정 3개를 준비한다.')
    result = TurnResult(state=before.model_copy(deep=True))
    rid = next(rid for rid, row in before.rows.items() if row.path == 'release_scope.features')
    result.state.cells[f'release_scope.features.included_in_release@{rid}'] = cell(False)
    source = Source('기능을 출시 범위에서 제외해 줘.')
    plan = type('Plan', (), {'operations': [TurnOperation(
        action='replace', path='release_scope.features.included_in_release', item=rid,
        value=False, quotes=[source.text])]})()
    assert reconcile_release_feature_count(before, result, plan, source, 0, len(source.text)) == []
    assert result.state.cells[key].value == before.cells[key].value


def test_empty_turn_repair_does_not_retry_identical_empty_candidate():
    calls = []
    def repair(_):
        calls.append(1)
        return TurnRepair()

    with pytest.raises(ModelError) as error:
        run_model_stage(repair, {}, TurnRepair, 'repair_turn', budget=RecoveryBudget(),
                        check=lambda _: ['empty_turn_repair'])
    assert list(error.value.issues) == ['empty_turn_repair']
    assert len(calls) == 1


def test_clarification_target_requires_real_leaf_and_row():
    template, state = incident_state()
    processor = type('Processor', (), {'fields': template.fields, 'template': template})()
    rid = next(rid for rid, row in state.rows.items() if row.path == 'release_scope.features')
    assert not _valid_question_target(processor, state, Target(path='release_scope.features'))
    assert not _valid_question_target(processor, state, Target(path='release_scope.features.done_criteria', item='R9999'))
    assert _valid_question_target(processor, state, Target(path='release_scope.features.done_criteria', item=rid))
