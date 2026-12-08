"""Replay the recorded comparison, with negative controls for missing coverage."""
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template
from extraction.completion_coverage import CompletionCoverageReview, reconcile_literal_completion_receipts, receipt_errors
from extraction.semantic_reviewer import SemanticReviewer, merge_recheck, reconcile_literal_completion_gaps
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import RecheckVerdict, StructuredDraft, StructuredField, StructuredVerdict

ROOT = Path(__file__).resolve().parent
PATH = 'release_scope.features.done_criteria'


@pytest.fixture
def recorded():
    data = json.loads((ROOT / 'fixtures/gpt_final09_completion_recheck.json').read_text(encoding='utf-8'))
    source_data = json.loads((ROOT / 'fixtures/gpt_final08_explicit_links.json').read_text(encoding='utf-8'))
    return data, Source(source_data['source'])


@pytest.mark.parametrize('variant', ['recorded', 'absent', 'opposite', 'unsupported'])
def test_recorded_recheck_is_reconciled_by_candidate_and_feature(recorded, variant, monkeypatch):
    data, source = recorded
    template = Template(ROOT.parent / 'templates/planning-template.json')
    _, report = inspect_candidate(template, ProjectState(), StructuredDraft.model_validate(data['draft']),
                                  source, 0, len(source.text))
    fields = {(f.path, f.local_key): f for f in report.normalized.fields}
    for index, changes in enumerate(data['changes']):
        if index == 1:
            before = StructuredDraft(fields=list(fields.values()))
        for change in changes:
            fields[change['path'], change['local_key']] = StructuredField.model_validate(change['after'])
    draft = StructuredDraft(fields=list(fields.values()))
    candidate, report = inspect_candidate(template, ProjectState(), draft, source, 0, len(source.text))
    assert not report.problems
    checked = RecheckVerdict.model_validate(data['recheck'])
    prior = StructuredVerdict.model_validate(data['prior'])
    for issue, check, fact, receipt in zip(prior.issues, checked.issue_checks, data['facts'], data['receipts'], strict=True):
        issue._stable_id = check.issue_id
        issue._completion_gap = True
        issue._completion_fact = {'fact': fact, 'receipt': receipt}
    segments = review_segments(source.text)
    field = fields[PATH, '예약 내역 조회']
    quote = segments[data['facts'][0]['source_ref']]
    if variant == 'absent':
        field.value.remove(quote)
    elif variant == 'opposite':
        field.value[field.value.index(quote)] = quote.replace('변경할 수 없다', '변경할 수 있다')
    elif variant == 'unsupported':
        checked.change_checks[0].status = 'unsupported'
    changes = data['changes'][-1]
    merged = merge_recheck(checked, prior.issues, changes, segments=segments)
    assert not merged.valid and len(merged.issues) >= 3
    result = reconcile_literal_completion_gaps(merged, prior.issues, draft, candidate.state, segments,
                                               checked.issue_checks, checked.change_checks, changes)
    assert result.valid == (variant == 'recorded')
    if variant != 'recorded':
        gaps = [i for i in result.issues if i._completion_gap]
        assert gaps and all([t.local_key for t in i.targets] == ['예약 내역 조회'] for i in gaps)
    else:
        # Replay the original recheck at the production boundary. The subsequent
        # final review is explicitly mocked as failed, since no reply was recorded.
        previous, _ = inspect_candidate(template, ProjectState(), before, source, 0, len(source.text))
        model = SimpleNamespace(supports_scoped_semantic_review=True, supports_scoped_completion_classification=True)
        reviewer = SemanticReviewer(model, template, template.fields, source.text, 0,
                                    {'previous_context': '', 'identities': {}}, RecoveryBudget(), None)

        def replay(phase, request, validate, *, normalize_receipt):
            assert phase == 'recheck'
            assert request['previous_changes'] == changes
            normalized = normalize_receipt(checked)
            assert not validate(normalized)
            return normalized

        observed = []

        def final(current, current_draft, *_args, final):
            observed.append(final)
            assert current is candidate and current_draft is draft
            return prior

        monkeypatch.setattr(reviewer, 'call_review', replay)
        monkeypatch.setattr(reviewer, 'full_review', final)
        pending = reviewer.recheck(candidate, draft, changes, prior.issues,
                                   previous_draft=before, previous_state=previous.state)
        assert observed == [True]
        assert not pending.valid


@pytest.mark.parametrize('value', ['exact', 'absent', 'negated', 'other_feature'])
def test_literal_receipts_require_the_same_feature_and_entire_source_sentence(value):
    quote = '완료된 점검 기록은 90일 동안 보관한다.'
    facts = [{'fact_id': 'S0-F0', 'source_ref': 0, 'disposition': 'required', 'claim': quote,
              'feature_ids': ['FEAT-001'], 'quotes': [quote]}]
    active = {'FEAT-001': {'done_criteria': {
        'exact': [quote], 'absent': [], 'negated': [quote.replace('90일', '30일')], 'other_feature': [],
    }[value]}, 'FEAT-002': {'done_criteria': [quote]}}
    review = CompletionCoverageReview.model_validate({'checks': [{'fact_id': 'S0-F0', 'decision': 'missing',
        'bindings': [], 'missing_feature_ids': ['FEAT-001'], 'source_quotes': [quote], 'reason': '누락 판정'}],
        'additional_conditions': []})
    result = reconcile_literal_completion_receipts(review, facts, [quote], active)
    assert not receipt_errors(result, facts, [quote], active)
    assert (result.checks[0].decision == 'covered') == (value == 'exact')
