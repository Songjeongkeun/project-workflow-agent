# 첨부 진단 응답과 저장 요구사항의 읽기 계약을 검증한다.

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.action_routing import command_for, plan_actions
from core.read_queries import query_spec, read_message, stored_read_spec
from core.read_targets import matching_targets, read_targets
from core.request_planning import (RequestPlan, read_collection_scope_issues,
                                   structural_issues, undecided_read_scope_issues)
from questions.simple_questions import (Need, Plan, QuestionPatch, Review, SourceGapCheck,
                                        _known_need, near_duplicate_need, source_gap_review_issues, to_review)
from tests.test_v1867_regression import ready_project


REPLAY = json.loads((Path(__file__).parent / 'fixtures' / 'v4_read_failure_replay.json').read_text(encoding='utf8'))
QUESTION_REPLAY = json.loads((Path(__file__).parent / 'fixtures' / 'v4_question_failure_replay.json').read_text(encoding='utf8'))


def test_recorded_fragmentation_and_selection_failure_are_not_accepted():
    fragmented = RequestPlan.model_validate(REPLAY['fragmented'])
    selection = RequestPlan.model_validate(REPLAY['misused_selection'])
    assert read_collection_scope_issues(fragmented, REPLAY['text']) == ['read_collection_fragmented']
    assert any(issue.startswith('selection_on_nondecision') for issue in structural_issues(selection, REPLAY['text']))
    parts = plan_actions(REPLAY['text'])
    assert [query_spec(part['text']) for part in parts] == [{'kind':'features'}, {'kind':'criteria'}]


def test_recorded_integrity_misclassification_is_rejected_and_read_only(tmp_path):
    wrong = RequestPlan.model_validate(REPLAY['wrong_status'])
    assert undecided_read_scope_issues(wrong, REPLAY['undecided_text']) == ['undecided_read_wrong_scope']
    project, model = ready_project(tmp_path)
    before = project.state_path.read_bytes()
    result = project.chat(REPLAY['undecided_text'])
    assert result['actions'][0]['status'] == 'success'
    assert '미확정 사항' in result['message']
    assert '무결성 정책' not in result['message']
    assert project.state_path.read_bytes() == before
    model.assert_not_called()


def test_undecided_read_shows_active_and_deferred_questions_without_mutation(tmp_path):
    from core.planning_schema import Question, Target

    project, model = ready_project(tmp_path)
    state=project.read()
    state.questions.append(Question(id='Q0101',kind='missing',text='접근 범위를 정해 주세요.',
                                    target=Target(path='policies.eligibility_and_permissions')))
    state.deferred_questions.append(Question(id='Q0102',kind='missing',text='표시 형식을 정해 주세요.',
                                             target=Target(path='user_experience.flow')))
    project._commit(state,None)
    before=project.state_path.read_bytes()
    output=project.chat(REPLAY['undecided_text'])
    assert output['actions'][0]['status']=='success'
    assert 'Q0101' in output['message'] and 'Q0102' in output['message']
    assert project.state_path.read_bytes()==before
    model.assert_not_called()


def test_collection_and_field_reads_use_saved_data_without_model(tmp_path):
    project, model = ready_project(tmp_path)
    before = project.state_path.read_bytes()
    text = REPLAY['text']
    result = project.chat(text)
    assert len(result['actions']) == 2
    assert [a['status'] for a in result['actions']] == ['success', 'success']
    document = project.template.export(project.read())
    for feature in document['release_scope']['features']:
        assert feature['name'] in result['message']
        for criterion in feature['done_criteria']:
            assert criterion in result['message']
    assert project.state_path.read_bytes() == before
    model.assert_not_called()


def test_collective_read_remains_available_while_required_question_is_active(tmp_path):
    from core.planning_schema import Question, Target

    project, model = ready_project(tmp_path)
    state=project.read()
    state.questions.append(Question(id='Q0101',kind='missing',text='확인할 정보원을 정해 주세요.',
                                    target=Target(path='policies.eligibility_and_permissions')))
    project._commit(state,None)
    before=project.state_path.read_bytes()
    result=project.chat(REPLAY['text'])
    assert [a['status'] for a in result['actions']]==['success','success']
    projection=project.chat('각 데이터 항목의 출처 알려줘.')
    assert projection['actions'][0]['status']=='success' and '사번' in projection['message']
    assert project.state_path.read_bytes()==before
    model.assert_not_called()


@pytest.mark.parametrize('phrase', ['각 데이터 항목의 출처 알려줘.', '모든 데이터 항목의 필수 여부 보여줘.'])
def test_collection_projection_uses_current_rows(tmp_path, phrase):
    project, model = ready_project(tmp_path)
    spec = stored_read_spec(project.template, project.read(), phrase)
    assert spec['kind'] == 'target'
    target = read_targets(project.template.export(project.read()))[spec['ref']]
    assert target.is_projection
    before = project.state_path.read_bytes()
    output = project.chat(phrase)
    assert output['actions'][0]['status'] == 'success'
    assert '사번' in output['message']
    assert project.state_path.read_bytes() == before
    model.assert_not_called()


def test_many_features_still_have_one_collection_projection(tmp_path):
    project, _ = ready_project(tmp_path)
    doc = deepcopy(project.template.export(project.read()))
    features = doc['release_scope']['features']
    for i in range(7, 17):
        row = deepcopy(features[0]); row['id'] = f'FEAT-{i:03d}';row['name'] = f'추가 기능 {i}'
        features.append(row)
    targets=read_targets(doc)
    match=matching_targets(targets, '각 기능의 완료 기준')
    assert len(match) == 1 and match[0].is_projection
    output,status=read_message(SimpleNamespace(export=lambda _state: doc), project.read(),
                               '각 기능의 완료 기준 보여줘.', spec={'kind':'criteria'})
    assert status == 'success' and '추가 기능 16 완료 기준' in output


@pytest.mark.parametrize('text,expected', [
    ('삭제 정책을 보여줘.', '@read'), ('삭제 정책을 변경해 줘.', None),
    ('현재 보관 기간을 알려줘.', '@read'), ('현재 보관 기간을 60일로 변경해 줘.', None),
    ('교육 신청을 삭제해 줘.', None), ('데이터 항목을 추가해 줘.', None),
])
def test_lookup_does_not_swallow_changes(text, expected):
    assert command_for(text) == expected


def test_empty_question_review_must_audit_real_source_gap(tmp_path):
    project, _ = ready_project(tmp_path)
    state = project.read()
    row_id = next(row for row,meta in state.rows.items() if meta.label == '사번')
    key='DT1'
    targets={key:{'path':'data_rules.fields.source','item':row_id}}
    candidates=[{'target':key,'field':'사번'}]
    blank=Review(remove=[],add=[],keep_open=[],complete=True,unresolved_reason=None)
    assert source_gap_review_issues(blank,candidates,Plan(questions=[],existing_updates=[]),targets,state) == ['source_gap_review_incomplete']
    checked=blank.model_copy(update={'source_gap_checks':[SourceGapCheck(target=key,disposition='question',reason='권한 경계 확인 필요')]})
    assert source_gap_review_issues(checked,candidates,Plan(questions=[],existing_updates=[]),targets,state) == ['source_gap_question_missing']
    deferred=blank.model_copy(update={'source_gap_checks':[SourceGapCheck(target=key,disposition='defer',reason='구현 단계에서 결정 가능')]})
    assert source_gap_review_issues(deferred,candidates,Plan(questions=[],existing_updates=[]),targets,state) == []


def test_recorded_empty_question_draft_and_review_cannot_silently_finish():
    from core.model_runtime import ModelError, RecoveryBudget
    from core.planning_schema import ProjectState
    from questions.question_node import _question_request
    from questions.simple_questions import assess_simple
    from tests.test_v1866_regression import cell, incident_state

    template, state = incident_state()
    row_id = next(row for row, item in state.rows.items() if item.label == '사번')
    state.cells[f'data_rules.fields.required@{row_id}'] = cell(True)
    state.cells[f'data_rules.fields.source@{row_id}'].value = None
    initial = ProjectState()
    payload, check = _question_request(template, state, initial, template.export(state), [], '최초 원문')
    observed=[]
    model=SimpleNamespace(
        simple_question_plan=lambda _payload: Plan(questions=[],existing_updates=[]),
        simple_question_review=lambda review_payload: (
            observed.extend(review_payload['source_gap_candidates']) or
            Review(remove=[],add=[],keep_open=[],complete=True,unresolved_reason=None)))
    with pytest.raises(ModelError) as exc:
        assess_simple(model,payload,template,state,initial,RecoveryBudget(remaining=0),None,check)
    assert 'source_gap_review_incomplete' in exc.value.issues
    assert len(observed) == 1 and observed[0]['field'] == '사번'


def test_known_required_source_does_not_force_extra_question():
    from core.model_runtime import RecoveryBudget
    from core.planning_schema import ProjectState
    from questions.question_node import _question_request
    from questions.simple_questions import assess_simple
    from tests.test_v1866_regression import cell, incident_state

    template, state = incident_state()
    row_id = next(row for row, item in state.rows.items() if item.label == '사번')
    state.cells[f'data_rules.fields.required@{row_id}'] = cell(True)
    initial = ProjectState()
    payload, check = _question_request(template,state,initial,template.export(state),[],'최초 원문')
    model=SimpleNamespace(
        simple_question_plan=lambda _payload: Plan(questions=[],existing_updates=[]),
        simple_question_review=lambda _payload: Review(remove=[],add=[],keep_open=[],complete=True,unresolved_reason=None))
    result=assess_simple(model,payload,template,state,initial,RecoveryBudget(remaining=0),None,check)
    assert not result.questions and not result.dynamic_questions


def test_near_identical_question_decision_rejected_but_distinct_decision_preserved():
    common = dict(target='DT1', risk='security', evidence=['E1','E2'],priority=80,tier='P0')
    first=Need(**common,question='사용자 신원과 역할을 확인할 정보원은 무엇으로 할까요?',
               reason='정보원이 없으면 소유권과 역할 검증을 확정할 수 없습니다.')
    repeated=Need(**common,question='사용자 신원과 역할을 확인할 기준 정보원은 무엇으로 할까요?',
                  reason='정보원이 없으면 소유권 및 역할 검증을 확정할 수 없습니다.')
    different=Need(**common,question='그 정보원에서 권한 변경 이력을 얼마나 보관할까요?',
                   reason='감사 이력의 저장 기간은 조직의 보관 정책에 따라 결정해야 합니다.')
    assert near_duplicate_need(first,repeated)
    assert not near_duplicate_need(first,different)


def test_recorded_question_pair_is_the_same_decision_candidate():
    rows=QUESTION_REPLAY['recorded_duplicate_questions']
    assert rows[0]['target'] == rows[1]['target']
    needs=[Need(target='DT1',question=row['text'],reason=row['reason'],risk='security',
                evidence=[f'E{i}' for i,_ in enumerate(row['evidence'],1)],priority=80,tier='P0') for row in rows]
    assert rows[0]['evidence']==rows[1]['evidence']
    assert near_duplicate_need(*needs)
    assert Plan.model_validate(QUESTION_REPLAY['empty_draft']).questions == []
    assert Review.model_validate(QUESTION_REPLAY['empty_review']).complete


def test_recorded_existing_question_is_kept_instead_of_regenerated():
    from core.planning_schema import Evidence, Question, Target
    from tests.test_v1866_regression import incident_state

    _, state=incident_state()
    row_id=next(row for row,item in state.rows.items() if item.label=='사번')
    target={'path':'data_rules.fields.source','item':row_id}
    rows=QUESTION_REPLAY['recorded_duplicate_questions']
    refs=[Evidence(source='example',digest='fixture',start=0,end=len(quote),quote=quote)
          for quote in rows[0]['evidence']]
    state.questions.append(Question(id='Q0101',kind='missing',target=Target(**target),
                                    text=rows[0]['text'],evidence=refs))
    state.dynamic_question_reasons['Q0101']=rows[0]['reason']
    registry={f'E{i}':quote for i,quote in enumerate(rows[1]['evidence'],1)}
    incoming=Need(target='DT1',question=rows[1]['text'],reason=rows[1]['reason'],
                  risk='security',evidence=list(registry),priority=80,tier='P0')
    assert _known_need(incoming,target,state,state,registry)
    different=incoming.model_copy(update={'question':'권한 변경 이력은 며칠간 보관할까요?',
                                          'reason':'감사 이력 보관 기간을 정해야 합니다.'})
    assert not _known_need(different,target,state,state,registry)


def test_provider_question_patch_preserves_source_gap_receipt():
    receipt=SourceGapCheck(target='DT1',disposition='defer',reason='기존 결정으로 필수 경계가 정해져 있음')
    patch=QuestionPatch(remove=[],add=[],cancel_closures=[],blocking_issues=[],source_gap_checks=[receipt])
    assert to_review(patch).source_gap_checks==[receipt]
