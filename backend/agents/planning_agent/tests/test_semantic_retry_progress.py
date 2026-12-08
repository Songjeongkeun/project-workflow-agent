"""Bounded correction retries on the real common coordinator, no live API."""
from types import SimpleNamespace

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_schema import ProjectState, Template
from extraction.structured_initial import ingest_initial, StructuredDraft, StructuredPatch
from providers.gpt.contract_guidance import guide_request
from tests.test_stage3_semantic_review import (
    TEMPLATE, TEXT, SEG, SUMMARY, STORAGE, POLICY, field, issue,
    coverage_from_request, recheck_response,
)


@pytest.mark.parametrize('independent,change_second,expected_reviews,verified', [
    (True, False, 1, False),
    (True, True, 2, True),
    (False, False, 2, False),
])
def test_identical_rejected_candidate_stops_but_changed_candidate_is_reviewed(
        independent, change_second, expected_reviews, verified):
    t = Template(TEMPLATE)
    base = ProjectState()
    original = StructuredDraft(fields=[field(SUMMARY, '자료 신청 서비스'), field(STORAGE, SEG[2], 2)])
    missing = issue(POLICY)
    events = []
    calls = []
    rechecks = []

    def correct(req):
        calls.append(req)
        value = SEG[1] if change_second and len(calls) > 1 else '회원과 비회원 모두 이용한다.'
        return StructuredPatch(upsert=[field(POLICY, value, 1)])

    def review(req):
        if req['review_phase'] != 'recheck':
            return coverage_from_request(req, [missing] if req['verification_kind'] == 'initial' else [])
        rechecks.append(req)
        if change_second and len(rechecks) > 1:
            return recheck_response(req)
        bad = issue(POLICY, kind='unsupported', index=1, description=f'원문 권한 위반 {len(rechecks)}')
        return recheck_response(req, issues=[bad])

    model = SimpleNamespace(supports_scoped_semantic_review=True,
        supports_independent_semantic_recovery=independent,
        structured_extract=lambda _: original, structured_review=review, structured_correct=correct)
    budget = RecoveryBudget(2)
    result = ingest_initial(SimpleNamespace(model=model, template=t, fields=t.fields),
        base, TEXT, 'fixture.txt', budget=budget, trace=lambda n,d:events.append((n,d)))
    assert len(calls) == 2 and len(rechecks) == expected_reviews
    assert result.source_review_verified == verified
    assert (POLICY in result.state.cells) == verified
    if verified:
        assert result.state.cells[POLICY].value == SEG[1]
    assert any(n == 'structured_semantic_patch_rejected' and d['reason'] == 'repeated_rejected_candidate'
               for n,d in events) == (independent and not change_second)
    assert budget.remaining == 0
    assert base == ProjectState()


def test_target_binding_guidance_uses_existing_exact_group_row_field_contract():
    path = 'release_scope.features.done_criteria'
    p = {'repair_kind':'semantic', 'repair_targets':[
        {'path':path, 'local_key':'request', 'action':'upsert'},
        {'path':path, 'local_key':'approve', 'action':'upsert'}]}
    wire, task = guide_request(p, 'task', 'InitialTypedPatch', review=False)
    assert wire is p
    assert 'key는 해당 local_key를 그대로 사용' in task
    assert '같은 field라도 local_key가 다르면 별도 행' in task
    assert 'public_id/internal_id는 읽기 참조' in task
    assert guide_request(dict(p,repair_kind='structure'), 'task', 'InitialTypedPatch', review=False)[1] == 'task'
