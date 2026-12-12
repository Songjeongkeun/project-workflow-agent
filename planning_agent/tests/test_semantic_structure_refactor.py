# 동작을 유지하는 의미 검증 리팩터링의 계약을 검사한다.
from types import SimpleNamespace

import pytest

from core.planning_logic import review_segments
from core.planning_schema import CoverageTarget
from extraction.semantic_references import (
    source_line_segments, read_cells, read_source_indices, source_indices_for_cells,
    review_draft, candidate_rows,
)
from extraction.semantic_coordinator import _RejectedCorrections
from extraction.semantic_correction import _issue_permissions, semantic_permissions
from extraction.semantic_reviewer import SemanticReviewer
from extraction.structured_contracts import StructuredVerdict, issue_records
from extraction.semantic_validator import apply_assessments
# Reuse the existing real candidate/State fixture, not a separate product pathway.
from tests.test_v4_stage01_assessment_locations import case, normalize


@pytest.mark.parametrize('line_end', ['\n', '\r\n'])
def test_form_line_numbering_stays_exact(line_end):
    text = line_end.join(['첫 문장이다.', '', '  둘째 문장이다. 셋째 문장이다.'])
    lines = text.strip().splitlines()
    expected = [(line, review_segments(line)) for line in lines]
    segments = [part for _, parts in expected for part in parts]
    assert source_line_segments(text, segments) == expected
    assert source_line_segments(text, [*segments, '없는 원문']) is None


@pytest.mark.parametrize('locations', ['none', 'single', 'repeat', 'invalid', 'row'])
def test_shared_evidence_uses_same_read_boundary(case, locations):
    target = CoverageTarget(path='release_scope.out_of_scope')
    row = CoverageTarget(path='release_scope.features', item=next(iter(case.state.rows)))
    items = {'none': [], 'single': [target], 'repeat': [target, target],
             'invalid': [CoverageTarget(path='release_scope.not_a_field')],
             'row': [row]}[locations]
    state = case.state.model_copy(deep=True)
    segments = review_segments(case.source.text)
    cells = [cell for loc in items for cell in read_cells(loc, case.template, case.state, case.aliases).values()]
    assert source_indices_for_cells(cells, segments) == read_source_indices(items, case.template, case.state, case.aliases, segments)
    assert case.state == state


@pytest.mark.parametrize('independent', [True, False])
def test_rejected_candidate_state_is_local_and_reset_contract(case, independent):
    history = _RejectedCorrections()
    feedback = {'reason': 'new_changed_field_error', 'issues': ['실패']}
    assert history.record_feedback(feedback)
    assert not history.record_feedback(dict(feedback))
    history.record_candidate(case.draft)
    assert history.contains_candidate(case.draft)
    changed = case.draft.model_copy(deep=True)
    changed.fields[0].quotes = ['다른 근거']
    assert not history.contains_candidate(changed)
    history.reset(independent=independent)
    assert history.feedback is None
    assert history.contains_candidate(case.draft) is (not independent)
    assert history.record_feedback(feedback) is independent
    assert _RejectedCorrections().record_feedback(feedback)


@pytest.mark.parametrize('contextual', [False, True])
def test_issue_permission_wrapper_keeps_explicit_and_contextual_rights_separate(case, contextual):
    kwargs = {'draft': case.draft, 'existing_state': case.state} if contextual else {}
    count = len(review_segments(case.source.text))
    verdict = StructuredVerdict(valid=False, issues=[case.issue])
    assert _issue_permissions(case.issue, case.template, count, **kwargs) == semantic_permissions(verdict, case.template, count, **kwargs)[0]


@pytest.mark.parametrize('scoped', [False, True])
def test_request_payload_contract(case, scoped):
    reviewer = object.__new__(SemanticReviewer)
    reviewer.template = case.template
    reviewer.window = case.source.text
    reviewer.segments = review_segments(case.source.text)
    reviewer.payload = {'previous_context': '', 'identities': {}, 'existing': {}}
    reviewer.fields = {}
    reviewer.scoped = scoped
    reviewer.completion_auditor = SimpleNamespace(verify_form_completion=lambda *a: False)
    reviewer.policy_units = {}
    reviewer.explicit_links = {}
    reviewer.field_audit_required = False
    candidate = SimpleNamespace(state=case.state)
    issues = [case.issue]
    state_before = case.state.model_copy(deep=True)
    draft_before = case.draft.model_copy(deep=True)
    expected = {
        'source_text': reviewer.window, 'source_segments': reviewer.segments,
        'previous_context': '', 'fields': {}, 'identities': {},
        'candidate_json': case.template.export(case.state),
        'current_draft': [f.model_dump(mode='json', exclude={'quotes'}) for f in case.draft.fields],
        'previous_changes': [], 'previous_issues': [i.model_dump(mode='json') for i in issues],
    }
    if scoped:
        expected.update(source_segments=[{'index': i, 'text': s} for i, s in enumerate(reviewer.segments)],
            current_draft=review_draft(case.draft, reviewer.segments),
            candidate_rows=candidate_rows(case.draft, case.state, case.template),
            previous_issues=issue_records(issues), existing={})
        actual = reviewer.scoped_request(candidate, case.draft, previous_issues=issues)
    else:
        actual = reviewer.request_context(candidate, case.draft, previous_issues=issues)
    assert actual == expected
    assert list(actual) == list(expected)
    assert case.state == state_before and case.draft == draft_before


def test_unrelated_read_still_cannot_grant_write_authority(case):
    before = case.state.model_copy(deep=True)
    verdict = StructuredVerdict(valid=False, issues=[case.issue])
    reviewed = apply_assessments(normalize(case), verdict, case.template, case.draft, case.state, review_segments(case.source.text))
    assert not reviewed.valid and not reviewed.issues[0].targets
    assert case.state == before and verdict.issues[0].targets == case.issue.targets
