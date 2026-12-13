# 읽기 전용 조회 분류 동작을 검증한다.

import pytest
from core.action_routing import command_for, plan_actions
from core.read_queries import query_spec
from tests.test_v1867_regression import ready_project


@pytest.mark.parametrize('text,kind',[
 ('이용 권한 정책 알려줘','permissions'),('접근 권한 정책 알려줘','permissions'),
 ('수정된 보관 정책 보여줘','retention'),('변경된 보관 정책 보여줘','retention')])
def test_policy_reads_return_actual_content_without_mutation(tmp_path,text,kind):
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    assert query_spec(text)=={'kind':kind}
    out=p.chat(text)
    assert out['actions'][0]['status']=='success'
    doc=p.template.export(p.read())
    expected=doc['policies']['eligibility_and_permissions'] if kind=='permissions' else doc['data_rules']['storage_and_management']
    assert expected in out['message']
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


@pytest.mark.parametrize('name',['신청 취소','자료 검색','수량 조정'])
def test_shared_feature_scope(name):
    actions=plan_actions(name+' 기능의 완료 기준과 예외 처리를 보여줘')
    assert len(actions)==2
    assert all(query_spec(a['text']).get('subject')==name for a in actions)


def test_suggestion_read_not_generation(tmp_path):
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    assert command_for('현재 제안 보여줘.')=='/suggestions'
    out=p.chat('현재 제안 보여줘.')
    assert out['actions'][0]['status']=='success'
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


@pytest.mark.parametrize('scope',['전체','모든','프로젝트 전체'])
def test_explicit_global_scope(tmp_path,scope):
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    out=p.chat('신청 취소 기능의 완료 기준과 '+scope+' 예외 처리를 보여줘')
    assert [a['status'] for a in out['actions']]==['success','success']
    assert query_spec(scope+' 예외 처리 보여줘')=={'kind':'exceptions'}
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


@pytest.mark.parametrize('name',['재고 조정','출고 관리','입고 기록','광고 등록','자료 검색'])
def test_nouns_do_not_split_and_later_read_survives(tmp_path,name):
    text=name+' 기능의 완료 기준을 보여주고 기술 스택도 알려줘.'
    actions=plan_actions(text)
    assert len(actions)==2
    assert query_spec(actions[0]['text'])=={'kind':'criteria','subject':name}
    assert query_spec(actions[1]['text'])=={'kind':'technology'}
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    out=p.chat(text)
    assert [a['status'] for a in out['actions']]==['blocked','success']
    assert 'React' in out['message']
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


def test_compound_not_single_read():
    assert query_spec('재고 조정 기능의 완료 기준을 보여주고 기술 스택도 알려줘.') is None


def _project_with_named_milestone(tmp_path):
    from core.planning_schema import Row
    from proposals.proposal_flow import digest
    from tests.test_v1866_regression import cell

    project, model = ready_project(tmp_path)
    state = project.read()
    row_id = f'R{state.next_row:04d}'
    state.next_row += 1
    row_path = 'release_plan.milestones'
    state.rows[row_id] = Row(path=row_path, label='교육 신청')
    state.cells[f'{row_path}.stage@{row_id}'] = cell('교육 신청')
    state.cells[f'{row_path}.schedule@{row_id}'] = cell('개발 종료 후 5일 이내')
    state.source_review_digest = digest(project.template.export(state))
    project._commit(state, None)
    return project, model


@pytest.mark.parametrize('text,status,expected', [
    ('출시 계획 말해줘', 'success', '개발 종료 후 5일 이내'),
    ('출시 계획 및 검증 보여줘', 'success', '개발 종료 후 5일 이내'),
    ('교육 신청 일정 알려줘', 'success', '개발 종료 후 5일 이내'),
    ('교육 신청 담당 알려줘', 'success', '아직 정해지지 않았어요'),
    ('교육 목록 조회 보여줘', 'success', '교육 목록 조회 (출시 포함)'),
    ('feat-002 보여줘', 'success', '교육 목록 조회 (출시 포함)'),
    ('FEAT-002 완료 기준 보여줘', 'success', '교육 목록 조회 완료 기준'),
    ('사번 출처 알려줘', 'success', '사번 · 출처'),
    ('교육 신청을 보여줘', 'blocked', '어느 항목을 조회할까요?'),
    ('출시 계획의 교육 신청 보여줘', 'success', '개발 종료 후 5일 이내'),
    ('FEAT-999 완료 기준 보여줘', 'blocked', '조회 대상을 찾을 수 없어요'),
])
def test_dynamic_queries_without_model(tmp_path, text, status, expected):
    from unittest.mock import Mock

    project, model = _project_with_named_milestone(tmp_path)
    project.processor.plan_request = Mock(side_effect=AssertionError('must be local'))
    project.processor.review_request = Mock(side_effect=AssertionError('must be local'))
    before = project.state_path.read_bytes()
    result = project.chat(text)
    assert result['actions'][0]['status'] == status
    assert expected in result['message']
    assert project.state_path.read_bytes() == before
    project.processor.plan_request.assert_not_called()
    project.processor.review_request.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize('resolution', ['stored_ref', 'hallucinated_ref', 'needs_clarification'])
def test_semantic_read_validates_reference_and_uses_saved_value(tmp_path, resolution):
    from core.request_planning import RequestAction, RequestPlan, RequestReview

    project, model = _project_with_named_milestone(tmp_path)
    before = project.state_path.read_bytes()
    calls = []
    text = '교육을 언제 열기로 했지?'

    def plan(payload):
        calls.append('plan')
        if resolution == 'needs_clarification':
            return RequestPlan(clarification='어느 출시 일정을 조회할까요?')
        schedule = next(row for row in payload['read_targets']
                        if row['path'] == 'release_plan.milestones.schedule')
        ref = schedule['ref'] if resolution == 'stored_ref' else 'release_plan/missing/schedule'
        return RequestPlan(actions=[RequestAction(action='read', source_text=text,
                                                 query_kind='target', subject=ref)])

    def review(payload):
        calls.append('review')
        return RequestReview(valid=True, issues=[], reviewed_action_indices=[0] if payload['plan']['actions'] else [],
                             clarification_reviewed=bool(payload['plan']['clarification']))

    project.processor.plan_request = plan
    project.processor.review_request = review
    result = project.chat(text)
    if resolution == 'stored_ref':
        assert result['actions'][0]['status'] == 'success'
        assert '개발 종료 후 5일 이내' in result['message']
        assert calls == ['plan', 'review']
    elif resolution == 'needs_clarification':
        assert result['actions'][0]['status'] == 'blocked'
        assert '어느 출시 일정을 조회할까요?' in result['message']
        assert calls == ['plan', 'review']
    else:
        assert result['actions'][0]['status'] == 'blocked'
        assert 'review' not in calls
        assert '개발 종료 후 5일 이내' not in result['message']
    assert project.state_path.read_bytes() == before
    model.assert_not_called()


@pytest.mark.parametrize('text', [
    '교육 신청 일정을 바꿔줘',
    '교육 신청 일정을 바꾸고 출시 계획 말해줘',
    '교육 신청의 일정만 삭제해줘',
    '출시 계획에 새 일정 추가해줘',
    'Q0001: 출시 계획 말해줘',
])
def test_mutations_and_answers_do_not_enter_local_lookup(tmp_path, text):
    from core.read_queries import stored_read_spec

    project, _ = _project_with_named_milestone(tmp_path)
    assert stored_read_spec(project.template, project.read(), text) is None


def test_active_question_and_removed_target_are_protected(tmp_path):
    from core.planning_schema import Question
    from core.read_queries import read_message, stored_read_spec

    project, _ = _project_with_named_milestone(tmp_path)
    state = project.read()
    query = '교육 신청 일정 알려줘'
    spec = stored_read_spec(project.template, state, query)
    state.questions = [Question(id='Q0002', kind='clarify')]
    assert stored_read_spec(project.template, state, query) is None
    row_id = next(key for key, row in state.rows.items() if row.path == 'release_plan.milestones')
    del state.rows[row_id]
    state.cells = {key: value for key, value in state.cells.items() if not key.endswith('@' + row_id)}
    answer, status = read_message(project.template, state, query, spec=spec)
    assert status == 'blocked'
    assert '개발 종료 후 5일 이내' not in answer
