from unittest.mock import Mock

import pytest

from core.model_runtime import GPT_USAGE_BUDGET_EXHAUSTED, ModelError
from core.planning_logic import review_segments
from core.planning_schema import AdvisoryDraft, CompletionReview
from core.request_planning import RequestAction
from extraction.form_completion import preserve_form_policies
from extraction.semantic_evidence import preserve_conditional_data_purpose
from extraction.structured_contracts import StructuredDraft, StructuredField
from main import Project, gpt_http_summary
from planning_agent import build_processor
from tests.test_initial_registration import filled
from tests.test_v1867_regression import ready_project
from tests.test_v1878_semantic_requests import semantic


def usage_error(reason='http_attempt_limit'):
    return ModelError('budget exhausted', kind=GPT_USAGE_BUDGET_EXHAUSTED, issues=[reason])


@pytest.mark.parametrize('reason,label', [('http_attempt_limit', 'HTTP 시도'), ('estimated_token_limit', '토큰')])
def test_budget_blocked_request_plan_explains_limit(tmp_path, reason, label):
    project, _ = ready_project(tmp_path)
    before = project.read()
    project.processor.review_request = Mock()
    project.processor.plan_request = Mock(side_effect=usage_error(reason))
    reply = project.chat('데이터 항목에 대한 개선안을 제안해 줘.')
    assert reply['actions'][0]['status'] == 'blocked'
    assert label + ' 한도' in reply['message']
    assert '같은 프로젝트' in reply['message']
    assert project.read() == before


def test_budget_blocked_edit_persists_original_and_correct_retry_id(tmp_path):
    project, _ = ready_project(tmp_path)
    text = '보관 기간을 60일에서 90일로 변경해 줘.'
    original = project.template.export(project.read())
    semantic(project, [RequestAction(action='requirements', source_text=text)])
    project.processor.plan_turn = Mock(side_effect=usage_error())
    for request in (text, '/retry-input I0001'):
        reply = project.chat(request)
        assert 'HTTP 시도 한도' in reply['message']
        assert '/retry-input I0001' in reply['message']
    reopened = Project(tmp_path, 'V1867', project.template, project.processor)
    assert [(row.id, row.text, row.status) for row in reopened.read().input_requests] == [('I0001', text, 'pending')]
    assert reopened.template.export(reopened.read()) == original


@pytest.mark.parametrize('blocked', [False, True])
def test_optional_proposal_empty_and_budget_blocked_are_distinct(tmp_path, blocked):
    project, _ = ready_project(tmp_path)
    text = '데이터 항목에서 개선할 점이 있다면 후보로만 제안해 줘.'
    before = project.template.export(project.read())
    semantic(project, [RequestAction(action='propose', source_text=text, optional_recommendation=True,
                                     recommendation_kinds=['S'], patch_areas=['data'])])
    project.processor.suggest = Mock(return_value=AdvisoryDraft(
        completion=[], technology=[], project_type=None, flow=None, exceptions=[]))
    project.processor.review_completion = (Mock(side_effect=usage_error()) if blocked else
                                           Mock(return_value=CompletionReview(conflicts=[])))
    reply = project.chat(text)
    if blocked:
        assert 'HTTP 시도 한도' in reply['message'] and '요청을 다시 보내' in reply['message']
        assert project.read().proposal_generation_status == 'failed'
    else:
        assert '요청한 범위를 검토했어요. 제안할 개선 후보가 없어요.' in reply['message']
        assert project.read().proposal_generation_status == 'empty'
    assert '새로 제안할 필수 항목이 없어요.' not in reply['message']
    assert project.template.export(project.read()) == before
    project.processor.suggest.assert_called_once()
    project.processor.review_completion.assert_called_once()


PATH = 'policies.open_considerations'
VALUE = '확장 시 사용자 안내 문구를 추가로 검토한다.'

RELEASE_SCOPE_PATH = 'release_scope.out_of_scope'
PLATFORMS_PATH = 'release_scope.supported_platforms'
RELEASE_FIELDS = {path: {'type': 'list'} for path in (RELEASE_SCOPE_PATH, PLATFORMS_PATH)}


@pytest.mark.parametrize('retention_days,duplicate', [(45, True), (60, False)])
def test_official_form_only_removes_storage_sentence_when_both_clauses_are_preserved(retention_days, duplicate):
    behavior = 'policies.behavior_and_state_changes'
    storage = 'data_rules.storage_and_management'
    state_rule = '진행 상태에서 완료 상태로만 변경할 수 있다.'
    expiry = '완료 기록은 45일 보관한 뒤 삭제한다.'
    exempt = '진행 기록은 자동 삭제 대상에서 제외한다.'
    joined = f'완료 기록은 {retention_days}일 보관한 뒤 삭제하며, {exempt}'
    source = filled().replace('저장 및 관리 규칙: ', f'저장 및 관리 규칙: {expiry} {exempt}', 1)
    draft = StructuredDraft(fields=[
        StructuredField(path=behavior, value=f'{state_rule} {joined}', quotes=[state_rule, expiry, exempt]),
        StructuredField(path=storage, value=f'{expiry}\n{exempt}', quotes=[expiry, exempt]),
    ])
    result = preserve_form_policies(draft, {'source_text': source, 'fields': {}})
    assert result.fields[0].value == (state_rule if duplicate else draft.fields[0].value)
    assert result.fields[1] == draft.fields[1]


def test_form_preserves_conditional_requiredness_in_the_data_purpose():
    base = 'data_rules.fields.'
    source = (filled().replace('데이터 항목: 신청 사유', '데이터 항목: 완료 시각', 1)
                      .replace('필수 여부: 선택', '필수 여부: 완료 처리 시 필수', 1))
    draft = StructuredDraft(fields=[
        StructuredField(path=base + 'name', local_key='completed_at', value='완료 시각'),
        StructuredField(path=base + 'purpose', local_key='completed_at', value='처리 시각 기록'),
    ])
    segments = review_segments(source)
    result = preserve_conditional_data_purpose(draft, source, segments)
    assert result.fields[1].value == '처리 시각 기록. 완료 처리 시 필수.'
    assert '데이터 항목: 완료 시각' in result.fields[1].quotes[0]
    assert '필수 여부: 완료 처리 시 필수' in result.fields[1].quotes[0]
    assert all(f.path != base + 'required' for f in result.fields)
    assert preserve_conditional_data_purpose(result, source, segments) is result


def test_official_form_fills_missing_release_lists_with_original_quotes():
    text = (filled().replace('제외할 범위: ', '제외할 범위: 외부 정산， SMS 알림', 1)
                    .replace('지원 플랫폼: ', '지원 플랫폼: 내장 웹', 1))
    payload = {'source_text': text, 'fields': RELEASE_FIELDS}
    draft = StructuredDraft(fields=[])
    result = preserve_form_policies(draft, payload)
    assert result.fields == [
        StructuredField(path=RELEASE_SCOPE_PATH, value=['외부 정산', 'SMS 알림'], quotes=['외부 정산， SMS 알림']),
        StructuredField(path=PLATFORMS_PATH, value=['내장 웹'], quotes=['내장 웹']),
    ]
    assert draft.fields == []
    assert preserve_form_policies(result, payload) is result


@pytest.mark.parametrize('value', [[], ['PC 웹']])
def test_official_form_does_not_override_an_existing_release_field(value):
    text = filled().replace('지원 플랫폼: ', '지원 플랫폼: 모바일 웹', 1)
    existing = StructuredField(path=PLATFORMS_PATH, value=value)
    draft = StructuredDraft(fields=[existing])
    assert preserve_form_policies(draft, {'source_text': text, 'fields': RELEASE_FIELDS}) is draft


@pytest.mark.parametrize('value', [
    '미정', '없음', 'PC 웹,', 'PC 웹 또는 모바일 앱', 'PC 웹, Android(검토 중)',
    'PC 웹은 지원하지 않음', 'PC 웹\n  이후 내부 검토 필요',
])
def test_ambiguous_release_text_is_left_to_the_existing_review(value):
    text = filled().replace('지원 플랫폼: ', '지원 플랫폼: ' + value, 1)
    draft = StructuredDraft(fields=[])
    assert preserve_form_policies(draft, {'source_text': text, 'fields': RELEASE_FIELDS}) is draft


def test_explicit_form_consideration_is_added_once_and_other_values_survive(tmp_path):
    text = filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + VALUE, 1)
    project, _ = ready_project(tmp_path)
    fields = build_processor(project.template).fields
    payload = {'source_text': text, 'fields': fields}
    existing = StructuredField(path=PATH, value=['결정은 미정이다.'], quotes=['결정은 미정이다.'])
    draft = StructuredDraft(fields=[existing])
    candidate = preserve_form_policies(draft, payload)
    assert draft.fields[0].value == ['결정은 미정이다.']
    assert candidate.fields[0].value == ['결정은 미정이다.', VALUE]
    assert candidate.fields[0].quotes == ['결정은 미정이다.', VALUE]
    assert preserve_form_policies(candidate, payload) is candidate

    alternate = StructuredDraft(fields=[StructuredField(path='policies.behavior_and_state_changes',
                                value='상태를 남긴다. ' + VALUE)])
    assert preserve_form_policies(alternate, payload) is alternate
    paraphrase = StructuredDraft(fields=[StructuredField(path='data_rules.fields.format_and_structure',
                                 value='날짜와 시각, 시간 단위', quotes=['추가 고려 사항: ' + VALUE])])
    assert preserve_form_policies(paraphrase, payload) is paraphrase


@pytest.mark.parametrize('confirmed', [False, True])
def test_form_confirmed_processing_unit_moves_without_losing_open_items(confirmed):
    unit = '접수 일시와 마감 일시는 시간 단위로 기록한다.'
    pending = '접수 마감 시점은 미정이다.'
    policy = '담당자가 접수를 종료한다.'
    path = 'policies.behavior_and_state_changes'
    text = filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + unit, 1)
    payload = {'source_text': text, 'fields': {PATH: {'type': 'list'}, path: {'type': 'text'}}}
    behavior = StructuredField(path=path, value=policy, quotes=[policy])
    existing = StructuredField(path=PATH, value=[pending, unit], quotes=[pending, '추가 고려 사항: ' + unit])
    if confirmed:
        behavior = behavior.model_copy(update={'value': f'{policy}\n{unit}', 'quotes': [policy, unit]})
    draft = StructuredDraft(fields=[behavior, existing])
    normalized = preserve_form_policies(draft, payload)
    assert normalized.fields == [
        StructuredField(path=path, value=f'{policy}\n{unit}', quotes=[policy, unit]),
        StructuredField(path=PATH, value=[pending], quotes=[pending]),
    ]
    assert existing.value == [pending, unit]
    assert preserve_form_policies(normalized, payload) is normalized


def test_form_confirmed_processing_unit_keeps_a_grounded_data_format():
    unit = '접수 일시는 시간 단위로 기록한다.'
    path = 'policies.behavior_and_state_changes'
    text = filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + unit, 1)
    payload = {'source_text': text, 'fields': {PATH: {'type': 'list'}, path: {'type': 'text'}}}
    data = StructuredField(path='data_rules.fields.format_and_structure', local_key='date',
                           value='날짜와 시각, 시간 단위', quotes=[unit])
    existing = StructuredField(path=PATH, value=[unit], quotes=[unit])
    assert preserve_form_policies(StructuredDraft(fields=[data, existing]), payload).fields == [data]


@pytest.mark.parametrize('verb,whole_rule', [
    ('기록하며,', True),
    ('기록하고', True),
    ('기록하지 않으며,', False),
])
def test_policy_compound_sentences_preserve_rule_and_remove_repeated_pending(verb, whole_rule):
    path = 'policies.behavior_and_state_changes'
    unit = '접수 일시는 시간 단위로 기록한다.'
    pending = '접수 마감 시점은 미정이다.'
    opening = '담당자가 접수를 종료한다.'
    continuation = '마감 시각 이후에는 수정할 수 없다.'
    compound = f'접수 일시는 시간 단위로 {verb} {continuation}'
    source = filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + unit, 1)
    payload = {'source_text': source, 'fields': {PATH: {'type': 'list'}, path: {'type': 'text'}}}
    draft = StructuredDraft(fields=[
        StructuredField(path=path, value=f'{opening} {pending} {compound}', quotes=[opening, pending, unit]),
        StructuredField(path=PATH, value=[pending], quotes=[pending]),
    ])
    result = preserve_form_policies(draft, payload)
    expected = f'{opening} {compound}'
    assert result.fields[0].value == (expected if whole_rule else f'{expected}\n{unit}')
    assert result.fields[0].quotes == [opening, unit]
    assert result.fields[1] == draft.fields[1]
    assert preserve_form_policies(result, payload) is result


def test_form_tentative_processing_unit_remains_open():
    value = '가능하면 접수 일시는 시간 단위로 기록한다.'
    text = filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + value, 1)
    payload = {'source_text': text, 'fields': {PATH: {'type': 'list'},
               'policies.behavior_and_state_changes': {'type': 'text'}}}
    result = preserve_form_policies(StructuredDraft(fields=[]), payload)
    assert result.fields == [StructuredField(path=PATH, value=[value], quotes=[value])]


@pytest.mark.parametrize('form', [
    '추가 고려 사항: ' + VALUE,
    filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + VALUE + '\n  별도 승인 시만 적용한다.', 1),
    filled().replace('추가 고려 사항: ', '추가 고려 사항: ' + VALUE + ' 적용 대상은 추후 확정한다.', 1),
])
def test_plain_text_and_ambiguous_considerations_use_original_flow(tmp_path, form):
    draft = StructuredDraft(fields=[])
    project, _ = ready_project(tmp_path)
    fields = build_processor(project.template).fields
    assert preserve_form_policies(draft, {'source_text': form, 'fields': fields}) is draft


@pytest.mark.parametrize('label,path', [
    ('이용 조건 및 권한', 'policies.eligibility_and_permissions'),
    ('동작 규칙 및 상태 변화', 'policies.behavior_and_state_changes'),
])
def test_blank_form_policy_has_exact_original_text_and_preserves_existing_values(label, path):
    value = '담당자만 승인할 수 있다. 이미 종료된 건은 다시 처리할 수 없다.'
    text = filled().replace(label + ': ', label + ': ' + value, 1)
    payload = {'source_text': text, 'fields': {path: {'type': 'text', 'label': label}}}
    empty = StructuredDraft(fields=[])
    candidate = preserve_form_policies(empty, payload)
    assert candidate.fields == [StructuredField(path=path, value=value, quotes=[value])]
    populated = StructuredDraft(fields=[StructuredField(path=path, value='기존 후보')])
    assert preserve_form_policies(populated, payload) is populated
    multiline = dict(payload, source_text=text.replace(value, value + '\n  사용 기록을 남긴다.', 1))
    assert preserve_form_policies(empty, multiline) is empty
    blank = dict(payload, source_text=text.replace(value, '해당 없음.', 1))
    assert preserve_form_policies(empty, blank) is empty


def test_diagnostic_http_summary_counts_new_attempts_replays_and_blocks_separately():
    events = [
        ('model_stage_attempt', {'stage': 'structured_extract'}),
        ('initial_response_replayed', {'provider': 'openai'}),
        ('model_stage_attempt', {'stage': 'structured_review_coverage'}),
        ('gpt_request', {'sdk_http_attempts': 1}),
        ('gpt_request', {'sdk_http_attempts': 1}),
        ('model_stage_attempt', {'stage': 'structured_correct'}),
        ('gpt_usage_budget_blocked', {'blocked_reason': 'http_attempt_limit'}),
    ]
    summary = gpt_http_summary([{'stage': name, 'data': data} for name, data in events], initial_analysis=True)
    assert summary == {'scope': 'initial_analysis', 'new_http_attempts': 2,
                       'attempts_by_stage': {'structured_review_coverage': 2},
                       'replayed_by_stage': {'structured_extract': 1},
                       'blocked_requests': [{'stage': 'structured_correct', 'reason': 'http_attempt_limit'}]}


@pytest.mark.parametrize('keep_valid', [False, True])
def test_optional_data_proposal_excludes_invalid_candidate_without_retry(tmp_path, keep_valid):
    from core.planning_schema import REVIEW_VERSION
    from proposals.proposal_flow import digest

    project, _ = ready_project(tmp_path)
    state = project.read()
    row, links = next((rid, state.cells['data_rules.fields.related_features@' + rid].value)
                      for rid, item in state.rows.items()
                      if item.path == 'data_rules.fields' and 'data_rules.fields.related_features@' + rid in state.cells)
    state.cells.pop('data_rules.fields.required@' + row, None)
    state.source_review_version = REVIEW_VERSION
    state.source_review_digest = digest(project.template.export(state))
    project._commit(state)
    before = project.template.export(project.read())
    text = '데이터 항목 개선 후보만 제안해 줘.'
    semantic(project, [RequestAction(action='propose', source_text=text, optional_recommendation=True,
                                     recommendation_kinds=['S'], patch_areas=['data'])])
    patches = [{'target': {'path': 'data_rules.fields.required', 'item': row},
                'value': True, 'previous_value': None, 'reason': '반려 시 필수이므로 기록한다.',
                'related_features': links}]
    if keep_valid:
        path = 'data_rules.fields.format_and_structure'
        cell = state.cells.get(path + '@' + row)
        patches.append({'target': {'path': path, 'item': row}, 'value': '문자열, 최대 200자',
                        'previous_value': cell.value if cell else None,
                        'reason': '데이터 형식의 길이 기준을 명확히 한다.', 'related_features': links})
    bad = AdvisoryDraft.model_validate({'completion': [], 'technology': [], 'project_type': None,
                                       'flow': None, 'exceptions': [], 'patches': patches})
    project.processor.suggest = Mock(return_value=bad)
    project.processor.review_completion = Mock(return_value=CompletionReview(
        conflicts=[], reviewed_patch_ids=['S1'] if keep_valid else []))

    reply = project.chat(text)

    assert project.read().proposal_generation_status == ('pending' if keep_valid else 'empty'), reply
    batch = project.read().advisory_batches[-1]
    assert [p.target.path for p in batch.draft.patches] == ([path] if keep_valid else [])
    assert project.template.export(project.read()) == before
    project.processor.suggest.assert_called_once()
    project.processor.review_completion.assert_called_once()


def test_gpt_data_proposal_guidance_targets_optional_data_only():
    from providers.gpt.contract_guidance import guide_request

    payload = {'proposal_policy': {'optional_patch_prefixes': ['data_rules.']}}
    guided, text = guide_request(payload, 'base', 'AdvisoryDraft', review=False)
    assert guided is payload and 'required=true는 항상 필수' in text
    payload = {'proposal_policy': {'optional_patch_prefixes': []}}
    assert guide_request(payload, 'base', 'AdvisoryDraft', review=False) == (payload, 'base')


@pytest.mark.parametrize('raw,expected', [('필수', True), ('선택', False), ('반려 시 필수', None)])
def test_official_required_value_is_anchored_by_data_row(raw, expected):
    from core.planning_logic import review_segments
    from extraction.semantic_evidence import preserve_explicit_data_required

    text = filled().replace('필수 여부: 선택', '필수 여부: ' + raw, 1)
    draft = StructuredDraft(fields=[StructuredField(path='data_rules.fields.name', local_key='reason',
                                                    value='신청 사유', quotes=['신청 사유'])])
    candidate = preserve_explicit_data_required(draft, text, review_segments(text))
    if expected is None:
        assert candidate is draft
    else:
        field = candidate.fields[-1]
        assert (field.path, field.local_key, field.value) == ('data_rules.fields.required', 'reason', expected)
        assert '데이터 항목: 신청 사유' in field.quotes[0] and '필수 여부: ' + raw in field.quotes[0]
        assert preserve_explicit_data_required(candidate, text, review_segments(text)) is candidate


def test_gpt_turn_plan_distinguishes_field_and_row_deletion():
    from providers.gpt.contract_guidance import guide_request

    payload = {'source_text': '용어 정의만 삭제해 줘.'}
    same, task = guide_request(payload, 'task', 'TurnPlan', review=False)
    assert same is payload and 'definition에 clear' in task and 'remove_item' in task
    regular = {'source_text': '보관 기간을 바꿔 줘.'}
    assert guide_request(regular, 'task', 'TurnPlan', review=False) == (regular, 'task')
