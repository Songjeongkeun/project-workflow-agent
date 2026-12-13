# 저장된 조건·조회 범위·미정 항목과 읽기 전용 동작을 검사한다.
from copy import deepcopy
from types import SimpleNamespace

import pytest

from core.action_routing import command_for, plan_actions
from core.data_requirement_read import conditional_statements, required_display
from core.planning_schema import Question, Target
from core.read_queries import query_spec, read_message, stored_read_spec
from core.read_targets import matching_targets, read_targets
from core.user_response import requirements_message, section_lines
from proposals.proposal_flow import digest
from tests.test_v1866_regression import cell, incident_state


@pytest.fixture
def saved_project():
    template, state = incident_state()
    # Use a second business domain and the existing generic stored schema.
    path = 'data_rules.fields'
    rows = [key for key, value in state.rows.items() if value.path == path]
    examples = [
        ('계정 식별', True),
        ('선택 메모', False),
        ('교육 표시. 신청 승인 시 필수.', None),
        ('교육 시작 확인. 진행 중 또는 완료 상태에서 필수.', None),
        ('교육 종료 확인. 종료 후 필수.', None),
        ('정원 확인. 필수 여부는 미정이다.', None),
        ('취소 가능 기한', None),
        ('남은 인원. 확인할 때 선택.', None),
        ('신청자 확인. 승인 시 필수. 반려 시 선택.', None),
        ('신청 시각', None),
        ('신청 기록. 모든 상태에서 필수.', None),
    ]
    assert len(rows) == len(examples)
    for rid, (purpose, required) in zip(rows, examples):
        state.cells[f'{path}.purpose@{rid}'] = cell(purpose)
        if required is not None:
            state.cells[f'{path}.required@{rid}'] = cell(required)
        else:
            state.cells.pop(f'{path}.required@{rid}', None)
    state.cells['policies.open_considerations'] = cell(['강의실 배정 방식은 미정이다.'])
    state.questions = []
    state.deferred_questions = []
    state.question_priorities = {}
    state.source_review_digest = digest(template.export(state))
    return template, state


@pytest.mark.parametrize('purpose,required,expected', [
    ('상태 확인. 반려 시 필수.', None, '조건부 필수 (반려 시 필수)'),
    ('검토. 결제 완료 또는 환불 대기 상태에서 필수.', None, '조건부 필수 (결제 완료 또는 환불 대기 상태에서 필수)'),
    ('확인할 때 선택.', None, '조건부 선택 (확인할 때 선택)'),
    ('입력. 승인 시 필수. 거절 시 선택.', None, '조건부 필수·선택 (승인 시 필수; 거절 시 선택)'),
    ('반려 시 필수.', True, True),
    ('반려 시 필수.', False, False),
    ('필수 여부는 미정이다.', None, '미정'),
    ('필수 조건이 미확정입니다.', None, '미정'),
    ('업무 식별', None, '미확인'),
    ('모든 상태에서 필수.', None, '미확인'),
    ('항상 필수.', None, '미확인'),
    ('작업 시 필수 여부 미정', None, '미확인'),
    ('처리 중 상태에서 필수가 아님.', None, '미확인'),
    ('사용자가 승인하는 경우에만 필수가 아님.', None, '미확인'),
    ('반려 시 필수. 반려 시 필수.', None, '조건부 필수 (반려 시 필수)'),
    (None, None, '미확인'),
])
def test_required_display_keeps_bool_and_only_explicit_conditions(purpose, required, expected):
    row = {'purpose': purpose, 'required': required}
    original = deepcopy(row)
    assert required_display(row) == expected
    assert row == original


@pytest.mark.parametrize('text', [
    '조건부 필수 데이터 항목과 각각의 필수 조건을 알려줘.',
    '현재 조건부 필수인 데이터 필드를 보여줘.',
    '데이터 항목 중 조건부 필수인 항목을 알려줘.',
    '전체 조건부 필수 항목 및 조건을 확인해 줘.',
])
def test_conditional_collection_filters_only_stored_conditions(saved_project, text):
    template, state = saved_project
    before = state.model_dump(mode='json')
    spec = {'kind': 'data', 'required_filter': 'conditional'}
    assert query_spec(text) == spec
    assert stored_read_spec(template, state, text) == spec
    assert plan_actions(text) == [{'text': text, 'command': '@read'}]
    out, status = read_message(template, state, text, spec=spec)
    assert status == 'success'
    rows = template.export(state)['data_rules']['fields']
    expected = [row['name'] for row in rows if any(kind == '필수' for kind, _ in conditional_statements(row))]
    assert len(expected) == 4
    assert [line.split(':', 1)[0] for line in out.splitlines()[1:]] == expected
    assert '확인할 때 선택' not in out and '모든 상태에서 필수' not in out
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('text', [
    '조건부 필수 데이터 항목과 각각의 필수 조건을 알려줘.',
    '조건부 필수 데이터 항목과 각각의 필수 조건',
])
@pytest.mark.parametrize('spec', [{'kind':'data'}, {'kind':'target','ref':'data_rules.fields'}])
def test_reviewed_collection_receipt_keeps_filter_even_if_verb_is_omitted(saved_project, text, spec):
    template, state = saved_project
    output, status = read_message(template, state, text, spec=spec)
    expected, _ = read_message(template, state, '조건부 필수 항목 알려줘.')
    assert status == 'success' and output == expected


def test_specific_target_is_not_overridden_by_collection_filter(saved_project):
    template, state = saved_project
    doc = template.export(state)
    targets = read_targets(doc)
    row_name = doc['data_rules']['fields'][0]['name']
    target, = matching_targets(targets, row_name + ' 필수 여부')
    text = '조건부 필수 항목을 알려줘.'
    output, status = read_message(template, state, text, spec={'kind':'target','ref':target.ref})
    assert status == 'success'
    assert row_name in output and '조건부 필수 데이터 항목' not in output


def test_full_data_state_and_required_projection_share_display(saved_project):
    template, state = saved_project
    before = state.model_dump(mode='json')
    document = template.export(state)
    rows = document['data_rules']['fields']
    output, status = read_message(template, state, '데이터 항목 보여줘.')
    assert status == 'success'
    assert output.count('필수 여부:') == len(rows)
    for row in rows:
        assert row['name'] in output
        assert '\n'.join(section_lines('필수 여부', required_display(row))) in output
    full = requirements_message(template, state)
    for label in ['조건부 필수 (신청 승인 시 필수)', '조건부 선택 (확인할 때 선택)', '필수 여부: 미정', '필수 여부: 미확인']:
        assert label in output and label in full
    targets = read_targets(document)
    projection = targets['data_rules.fields/*/required']
    assert projection.value == [(r['name'], required_display(r)) for r in rows]
    for row in rows:
        match, = matching_targets(targets, row['name'] + ' 필수 여부')
        assert match.value == required_display(row)
    assert template.export(state) == document
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('text', ['아직 확정되지 않은 사항이 뭐야?', '미정인 사항을 보여줘.', '미확정 내용을 알려줘.'])
def test_undecided_includes_saved_considerations_without_promoting_to_blockers(saved_project, text):
    template, state = saved_project
    before = state.model_dump(mode='json')
    spec = {'kind':'undecided'}
    assert stored_read_spec(template, state, text) == spec
    output, status = read_message(template, state, text, spec=spec)
    assert status == 'success'
    assert '강의실 배정 방식은 미정이다.' in output
    assert '활성 질문: 없음' in output
    assert '미승인 제안: 없음' in output
    assert state.model_dump(mode='json') == before


def test_active_question_guard_and_undecided_reporting(saved_project):
    template, state = saved_project
    state.questions.append(Question(id='Q0099', kind='missing', text='자료 제공 범위를 정해 주세요.', target=Target(path='policies.eligibility_and_permissions')))
    before = state.model_dump(mode='json')
    assert stored_read_spec(template, state, '조건부 필수 항목 알려줘.') is None
    assert stored_read_spec(template, state, 'Q0099: 담당 직원만 접근하도록 해 줘.') is None
    output, status = read_message(template, state, '미정 사항 알려줘.')
    assert status == 'success' and 'Q0099' in output and '강의실 배정 방식' in output
    assert state.model_dump(mode='json') == before


@pytest.mark.parametrize('text', [
    '조건부 필수 데이터 항목을 수정해 줘.',
    '조건부 필수 데이터 항목을 삭제해 줘.',
    '미정 사항을 확정하도록 변경해 줘.',
    '조건부 필수 항목을 추가하고 기술 스택도 알려줘.',
    '보관 기간을 60일로 변경하고 조건부 필수 항목을 알려줘.',
    'Q0001: 승인 시 필수로 정해 줘.',
])
def test_changes_not_intercepted_as_standalone_reads(saved_project, text):
    template, state = saved_project
    assert stored_read_spec(template, state, text) is None
    assert query_spec(text) is None
    assert any(action['command'] is None for action in plan_actions(text))


def test_conditional_no_match_does_not_expand_collection():
    template, state = incident_state()
    output, status = read_message(template, state, '조건부 필수 데이터 항목을 알려줘.')
    assert status == 'success'
    assert '확인하지 못했어요' in output
    assert '사번' not in output


@pytest.mark.parametrize('text,spec', [
    ('주요 기능 알려줘.', {'kind':'features'}),
    ('각 기능의 완료 기준 보여줘.', {'kind':'criteria'}),
    ('기술 스택 알려줘.', {'kind':'technology'}),
    ('보관 정책 알려줘.', {'kind':'retention'}),
    ('예외 처리 알려줘.', {'kind':'exceptions'}),
])
def test_existing_read_scope_and_no_write(saved_project, text, spec):
    template, state = saved_project
    before = state.model_dump(mode='json')
    assert query_spec(text) == spec
    answer, status = read_message(template, state, text, spec=spec)
    assert status == 'success' and answer
    assert state.model_dump(mode='json') == before


# The original accepted request plans from the user's actual six query runs.
# These are replayed at the renderer with the saved requirement document, not
# newly generated LLM responses. Runtime code contains no project-specific values.
import json
from pathlib import Path

REPLAY = json.loads((Path(__file__).parent / 'fixtures' / 'step1_stage03_read_replay.json').read_text(encoding='utf-8'))


@pytest.fixture
def recorded_project():
    from core.planning_schema import IDENTITIES, SYSTEM_OWNED_PATHS, ProjectState, Row, Template, REVIEW_VERSION, validate_state
    template = Template(Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json')
    state = ProjectState()
    document = REPLAY['requirements']
    seq = 0
    for section, fields in document.items():
        for key, value in fields.items():
            path = section + '.' + key
            if path in template.rows:
                for row in value:
                    seq += 1
                    rid = f'R{seq:04d}'
                    state.rows[rid] = Row(path=path, label=row[IDENTITIES[path]])
                    if path == 'release_scope.features':
                        state.public_ids[rid] = row['id']
                    for field, item in row.items():
                        leaf = path + '.' + field
                        if leaf not in SYSTEM_OWNED_PATHS and item not in (None, [], ''):
                            state.cells[leaf + '@' + rid] = cell(item)
            elif value not in (None, [], ''):
                state.cells[path] = cell(value)
    state.next_row = seq + 1
    state.next_feature_id = max(int(public_id.rsplit('-', 1)[1]) for public_id in state.public_ids.values()) + 1
    state.source_review_status = 'verified'
    state.source_review_version = REVIEW_VERSION
    state.source_review_digest = digest(template.export(state))
    assert template.export(state) == document
    validate_state(template, state)
    return template, state


@pytest.mark.parametrize('case', REPLAY['cases'], ids=lambda case:case['name'])
def test_actual_stage03_read_receipt_replay(recorded_project, case):
    template, state = recorded_project
    before = state.model_dump(mode='json')
    document = template.export(state)
    results = []
    for action in case['actions']:
        assert action['command'] == '@read'
        result, status = read_message(template, state, action['text'], spec=action['query'])
        assert status == 'success'
        results.append(result)
    output = '\n'.join(results)
    features = document['release_scope']['features']
    data = document['data_rules']['fields']
    name = case['name']
    if name == 'features':
        assert all(f"{f['name']} (출시 포함)" in output for f in features)
        assert output.count('(출시 포함)') == 7
        assert not any(item in output for item in document['release_scope']['out_of_scope'])
    elif name == 'criteria':
        assert all(output.count(c) == 1 for f in features for c in f['done_criteria'])
        assert output.count('  - ') == 14
    elif name == 'conditional':
        expected = [row for row in data if any(kind == '필수' for kind, _ in conditional_statements(row))]
        assert len(expected) == 4
        assert [line.split(':',1)[0] for line in output.splitlines()[1:]] == [row['name'] for row in expected]
        assert all(statement in output for row in expected for kind, statement in conditional_statements(row) if kind == '필수')
    elif name == 'technology_retention':
        assert all(row['choice'] in output for row in document['release_scope']['tech_stack'])
        assert document['data_rules']['storage_and_management'] in output
    elif name == 'data':
        assert len(data) == 11
        assert all(row['name'] in output for row in data)
        assert output.count('필수 여부:') == 11
        assert output.count('필수 여부: 조건부 필수') == 4
        assert '서버가 관리하는 자체 사용자 계정 데이터베이스' in output
    elif name == 'undecided':
        assert all(text in output for text in document['policies']['open_considerations'])
        assert '활성 질문: 없음' in output
    else:
        pytest.fail(f'unrecognized fixture: {name}')
    assert template.export(state) == document
    assert state.model_dump(mode='json') == before
