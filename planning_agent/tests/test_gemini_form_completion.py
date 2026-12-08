from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.model_runtime import ModelError
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template
from extraction.completion_coverage import CompletionAuditor
from extraction.form_completion import form_completion_review_guidance
from extraction.semantic_evidence import disproved_exception_completion_findings
from extraction.semantic_reviewer import SemanticReviewer
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import SemanticIssue, StructuredDraft, StructuredField
from providers.claude.adapter import ClaudeExtractor
from providers.common.extractor import CommonExtractor
from providers.gemini.adapter import GeminiIndependentExtractor
from providers.gpt.adapter import GPTExtractor
from storage.template_validator import feature_completion_blocks

FORM = Path(__file__).resolve().parents[1] / 'templates/planning_initial_input.txt'
NAME = '출입 신청'
CRITERIA = ['정상 요청은 한 건 저장한다.', '실패 시 기존 신청을 유지한다.']
NAME_PATH = 'release_scope.features.name'
CRITERIA_PATH = 'release_scope.features.done_criteria'


def source():
    return (FORM.read_text(encoding='utf-8-sig')
            .replace('기능명:', f'기능명: {NAME}', 1)
            .replace('완료 기준:\n- \n- ', '완료 기준:\n' + '\n'.join(f'- {item}' for item in CRITERIA), 1))


@pytest.mark.parametrize('extractor', [ClaudeExtractor, GeminiIndependentExtractor, GPTExtractor])
def test_form_extraction_repairs_missing_and_out_of_section_criteria(extractor):
    text = source()
    candidate = StructuredDraft(fields=[
        StructuredField(path=NAME_PATH, local_key='f', value=NAME, quotes=[NAME]),
        StructuredField(path=CRITERIA_PATH, local_key='f', value=[CRITERIA[0], '정책 문장'],
                        quotes=[CRITERIA[0]])])
    with patch.object(CommonExtractor, 'structured_extract', return_value=candidate):
        result = extractor().structured_extract(
            {'source_text': text, 'fields': {CRITERIA_PATH: 'list'}})
    criterion = next(f for f in result.fields if f.path == CRITERIA_PATH)
    assert criterion.value == criterion.quotes == CRITERIA
    assert result._form_completion_preserved
    assert '_form_completion_preserved' not in result.model_dump()
    assert candidate.fields[-1].value[-1] == '정책 문장'


@pytest.mark.parametrize('deviation', ['missing', 'extra', 'exact'])
@pytest.mark.parametrize('extractor', [ClaudeExtractor, GeminiIndependentExtractor, GPTExtractor])
def test_form_audit_detects_candidate_drift_without_inventory_call(deviation, extractor):
    model = extractor()
    expected = list(CRITERIA)
    stored = {'release_scope': {'features': [{'id': 'FEAT-001', 'name': NAME, 'done_criteria': expected}]}}
    if deviation == 'missing':
        expected.pop()
    elif deviation == 'extra':
        expected.append('정책 내용')
    snapshot = deepcopy(stored)
    auditor = CompletionAuditor(model)
    auditor.allow_form_completion = True
    with patch.object(model, 'completion_inventory', side_effect=AssertionError('inventory called')):
        if deviation == 'exact':
            assert auditor.audit(source(), stored) == []
        else:
            with pytest.raises(ModelError) as error:
                auditor.audit(source(), stored)
            assert error.value.issues == ('formal_completion_mismatch:FEAT-001',)
    assert stored == snapshot


@pytest.mark.parametrize('deviation', ['renamed', 'removed'])
def test_claude_active_form_rejects_feature_drift_before_recheck(deviation):
    model = ClaudeExtractor()
    template = Template(FORM.with_name('planning-template.json'))
    original = {'release_scope': {'features': [{'id': 'FEAT-001', 'name': NAME, 'done_criteria': CRITERIA}]}}
    candidate = deepcopy(original)
    if deviation == 'renamed':
        candidate['release_scope']['features'][0]['name'] = '다른 기능'
    else:
        candidate['release_scope']['features'].clear()
    reviewer = SemanticReviewer(model, template, template.fields, source(), 0,
                                {'previous_context': '', 'identities': {}}, None, None)
    reviewer.completion_auditor.allow_form_completion = True
    draft = StructuredDraft(fields=[])
    with (patch.object(template, 'export', return_value=candidate),
          patch.object(model, 'structured_review') as review,
          patch.object(model, 'completion_inventory') as inventory,
          pytest.raises(ModelError) as error):
        reviewer.recheck(SimpleNamespace(state=ProjectState()), draft, [], [],
                         previous_draft=draft, previous_state=ProjectState())
    assert error.value.issues == ('formal_completion_feature_set_mismatch',)
    review.assert_not_called()
    inventory.assert_not_called()


@pytest.mark.parametrize('variant', ['free_text', 'mismatched_name', 'existing'])
def test_gpt_falls_back_to_model_completion_review(variant):
    name = '다른 기능' if variant == 'mismatched_name' else NAME
    text = '자유 형식 요구사항이다.' if variant == 'free_text' else source()
    stored = {'release_scope': {'features': [{'id': 'FEAT-001', 'name': name, 'done_criteria': CRITERIA}]}}
    payload = {'source_text': text, 'review_phase': 'coverage', 'candidate_json': stored}
    if variant == 'existing':
        payload['existing'] = stored
    assert not form_completion_review_guidance(payload)

    model = GPTExtractor()
    auditor = CompletionAuditor(model)
    with patch.object(model, 'completion_inventory', side_effect=AssertionError('used existing inventory')):
        with pytest.raises(AssertionError, match='used existing inventory'):
            auditor.audit(text, stored)


def test_review_guidance_preserves_policy_exception_and_data_review():
    payload = {'source_text': source(), 'review_phase': 'accuracy', 'formal_completion_verified': True,
               'candidate_json': {'release_scope': {'features': [{'name': NAME, 'done_criteria': CRITERIA}]}}}
    guidance = form_completion_review_guidance(payload)
    assert '완료 기준 블록만 done_criteria의 기준' in guidance
    assert '권한·예외·정책·데이터 조건은 해당 필드에서 빠짐없이 검토' in guidance


def test_claude_wire_uses_form_guidance_only_for_matched_review():
    model = ClaudeExtractor()
    payload = {'source_text': source(), 'review_phase': 'accuracy', 'formal_completion_verified': True,
               'candidate_json': {'release_scope': {'features': [{'name': NAME, 'done_criteria': CRITERIA}]}}}
    with patch.object(model.runtime, 'request') as request:
        model.request(payload, 'task', StructuredDraft, review=True)
        assert '블록만 done_criteria의 기준' in request.call_args.args[2]
        model.request({**payload, 'source_text': '자유 입력'}, 'task', StructuredDraft, review=True)
        assert request.call_args.args[2] == 'task'
        model.request({**payload, 'formal_completion_verified': False}, 'task', StructuredDraft, review=True)
        assert request.call_args.args[2] == 'task'
        model.request(payload, 'task', StructuredDraft, review=False)
        assert request.call_args.args[2] == 'task'


@pytest.mark.parametrize('variant', [
    'proven', 'missing_guidance', 'changed_response', 'wrong_link', 'wrong_evidence',
    'outside_ref', 'criteria_drift', 'real_missing', 'real_relation', 'mixed_targets',
])
def test_exception_classification_requires_exact_linked_source_and_saved_values(variant):
    block = {
        '발생 상황': ('condition', '신청 항목 누락'),
        '시스템 처리': ('system_response', '요청을 저장하지 않는다.'),
        '사용자 안내': ('user_guidance', '항목 누락을 안내한다.'),
        '복구 방법': ('recovery', '항목을 입력하고 다시 요청한다.'),
        '관련 기능': ('related_features', NAME),
    }
    policy_label = '이용 조건 및 권한'
    text = source().replace(f'{policy_label}: ', f'{policy_label}: 담당자만 처리할 수 있다.')
    template = Template(FORM.with_name('planning-template.json'))
    fields = [StructuredField(path=NAME_PATH, local_key='f', value=NAME, quotes=[NAME]),
              StructuredField(path=CRITERIA_PATH, local_key='f', value=CRITERIA, quotes=CRITERIA)]
    if variant == 'wrong_link':
        end = text.index('제외할 범위:')
        start = text.index(f'기능명: {NAME}')
        text = text[:end] + text[start:end].replace(NAME, '출입 취소') + text[end:]
        fields += [StructuredField(path=NAME_PATH, local_key='g', value='출입 취소', quotes=['출입 취소']),
                   StructuredField(path=CRITERIA_PATH, local_key='g', value=CRITERIA, quotes=CRITERIA)]
    for label, (leaf, value) in block.items():
        quote = f'{label}: {value}'
        if label == '관련 기능':
            start = text.index('발생 상황:')
            text = text[:start] + text[start:].replace(f'{label}: ', quote, 1)
        else:
            text = text.replace(f'{label}: ', quote, 1)
        if variant == 'missing_guidance' and leaf == 'user_guidance':
            continue
        stored = {
            ('changed_response', 'system_response'): '요청을 저장한다.',
            ('wrong_link', 'related_features'): '출입 취소',
        }.get((variant, leaf), value)
        field_quote = f'{policy_label}: 담당자만 처리할 수 있다.' if (
            variant == 'wrong_evidence' and leaf == 'user_guidance') else quote
        kwargs = {'feature_keys': ['g' if stored != NAME else 'f']} if leaf == 'related_features' else {'value': stored}
        fields.append(StructuredField(path=f'policies.exceptions.{leaf}', local_key='e', quotes=[field_quote], **kwargs))
    if variant == 'criteria_drift':
        fields[1].value = CRITERIA[:1]
    source_doc = Source(text)
    result, report = inspect_candidate(template, ProjectState(), StructuredDraft(fields=fields),
                                       source_doc, 0, len(text))
    assert not report.issues, report.issues
    segments = review_segments(text)
    ref = segments.index('사용자 안내: 항목 누락을 안내한다.')
    if variant == 'outside_ref':
        ref = next(i for i, segment in enumerate(segments) if segment.startswith(policy_label))
    targets = [{'path': CRITERIA_PATH, 'local_key': 'f', 'action': 'upsert'}]
    if variant == 'mixed_targets':
        targets.append({'path': 'policies.eligibility_and_permissions', 'action': 'upsert'})
    issue = SemanticIssue(kind={'real_missing': 'missing', 'real_relation': 'relation'}.get(variant, 'classification'),
                          description='예외 결과를 완료 기준에도 넣어야 한다.', source_indices=[ref], targets=targets)
    actual = disproved_exception_completion_findings([issue], text, segments, template, report.normalized, result.state)
    assert actual == ([issue] if variant == 'proven' else [])


@pytest.mark.parametrize('variant', ['empty', 'unclear', 'partial'])
def test_unproven_form_boundaries_do_not_enable_literal_mode(variant):
    text = source()
    if variant == 'empty':
        text = text.replace('\n'.join(f'- {item}' for item in CRITERIA), '')
    elif variant == 'unclear':
        text = text.replace('- ' + CRITERIA[1], CRITERIA[1])
    else:
        text = text.split('[04', 1)[0]
    assert feature_completion_blocks(text) == {}


@pytest.mark.parametrize(('line', 'expected_count'), [
    ('사유는 반려 시 필수이다.', 1),
    ('사유: 반려 시 필수', 1),
    ('반려 시 사유 항목 필수', 1),
    ('사유는 반려 시 필수가 아니다.', 2),
    ('사유는 승인 시 필수이다.', 2),
    ('별도 사유는 반려 시 필수이다.', 2),
])
def test_dedupe_matches_same_field_condition_and_requiredness(line, expected_count):
    draft = StructuredDraft(fields=[
        StructuredField(path='data_rules.fields.name', local_key='reason', value='사유', quotes=['사유']),
        StructuredField(path='data_rules.input_validation', value=line, quotes=['사유']),
    ])
    model = GeminiIndependentExtractor()
    payload = {'source_text': '데이터 항목: 사유\n필수 여부: 반려 시 필수',
               'fields': {'data_rules.fields.required': 'bool', 'data_rules.input_validation': 'text'}}
    with patch.object(CommonExtractor, 'structured_extract', return_value=draft):
        candidate = model.structured_extract(payload)
    validation = next(f for f in candidate.fields if f.path == 'data_rules.input_validation')
    assert validation.value.splitlines()[0] == line
    assert len(validation.value.splitlines()) == expected_count
