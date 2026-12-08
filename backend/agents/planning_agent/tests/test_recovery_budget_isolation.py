"""Exercise the common coordinator, with simulated model responses and no API calls."""
from types import SimpleNamespace

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_schema import ProjectState, Template
from extraction.structured_initial import ingest_initial, StructuredDraft, StructuredPatch
from tests.test_stage3_semantic_review import (
    TEMPLATE, TEXT, SEG, SUMMARY, STORAGE, POLICY, field, issue,
    coverage_from_request, recheck_response,
)


@pytest.mark.parametrize('separate', [False, True])
@pytest.mark.parametrize('failure', ['candidate_validation', 'response_schema'])
def test_response_exhaustion_cannot_spend_semantic_budget(separate, failure):
    template = Template(TEMPLATE)
    original = StructuredDraft(fields=[field(SUMMARY,'자료 신청 서비스'), field(STORAGE,SEG[2],2)])
    missing = issue(POLICY)
    calls = []
    events = []
    budget = RecoveryBudget(remaining=5, correction_response_remaining=1)

    def review(req):
        if req['review_phase'] == 'recheck':
            return recheck_response(req)
        return coverage_from_request(req, [missing] if req['verification_kind'] == 'initial' else [])

    def correct(req):
        calls.append(req)
        # The old shared-budget path may recover on another correction request.
        if len(calls) <= 2:
            if failure == 'response_schema':
                raise ModelError('invalid model response', kind=failure)
            return StructuredPatch(upsert=[field(POLICY,'wrong value',quotes=['not in source'])])
        return StructuredPatch(upsert=[field(POLICY,SEG[1],1)])

    model = SimpleNamespace(supports_scoped_semantic_review=True,
        supports_independent_semantic_recovery=separate,
        structured_extract=lambda _: original, structured_review=review, structured_correct=correct)
    result = ingest_initial(SimpleNamespace(model=model, template=template, fields=template.fields),
        ProjectState(), TEXT, 'fixture.txt', budget=budget, trace=lambda n,d:events.append((n,d)))
    if separate:
        assert len(calls) == 2
        assert budget.remaining == 4 and budget.correction_response_remaining == 0
        assert result.review_blocked and POLICY not in result.state.cells
        assert not any(n == 'structured_semantic_retry_remaining_budget' for n,d in events)
    else:
        assert len(calls) == 3 and result.source_review_verified
        assert result.state.cells[POLICY].value == SEG[1]
        assert budget.correction_response_remaining == 1
