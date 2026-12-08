"""Source classification continuity, with real recorded receipts and explicit simulated decisions."""
from copy import deepcopy

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState
from extraction.completion_coverage import (
    CompletionAuditor, CompletionCoverageReview, CompletionInventory,
    SourceCondition, SupplementalCondition, condition_records, features,
    receipt_errors, _route_exact_additional_conflicts,
)
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft
from providers.gpt.adapter import GPTExtractor
from providers.claude.adapter import ClaudeExtractor
from providers.gemini.adapter import GeminiExtractor
from tests.test_completion_classification_conflict import (
    DOC, TEXT, WireAdapter, make_inventory, make_receipt,
)
from tests.test_final06_mixed_recovery import case as final06_case


class ScopedAdapter(WireAdapter):
    supports_scoped_completion_classification = True


def classify_as_other(payload):
    rows = deepcopy(payload['classification_scope'])
    for row in rows:
        for n, fact in enumerate(row['facts']):
            if f"S{row['source_ref']}-F{n}" in payload['disputed_fact_ids']:
                fact['disposition'] = 'other'
                fact['reason'] = '독립 원문 분류 결과'
    return CompletionInventory(segments=rows)


def test_opt_in_keeps_existing_provider_contracts():
    assert GPTExtractor.supports_scoped_completion_classification is True
    assert not getattr(ClaudeExtractor, 'supports_scoped_completion_classification', False)
    assert not getattr(GeminiExtractor, 'supports_scoped_completion_classification', False)


def test_disjoint_forward_disputes_preserve_other_facts_and_never_flip_twice():
    inv = make_inventory(dispositions=('required', 'required'))
    original = condition_records(inv)
    decisions = {'S0-F0': 'not_required', 'S1-F0': 'covered'}
    def review(p):
        return CompletionCoverageReview(checks=[make_receipt(f, decisions[f['fact_id']], p['candidate_requirements'])
                                                for f in p['source_conditions']])
    m = ScopedAdapter(inv, review, reclassify=classify_as_other)
    b = RecoveryBudget(5); a = CompletionAuditor(m, budget=b)
    assert a.audit(TEXT, DOC) == []
    assert m.requests[-1][0]['disputed_fact_ids'] == ['S0-F0']
    first = condition_records(next(iter(a.inventories.values())))
    assert first[1] == original[1] and first[0]['disposition'] == 'other'
    assert a.audit(TEXT, DOC) == [] and len(m.requests) == 3
    changed = deepcopy(DOC)
    changed['release_scope']['features'][1]['done_criteria'].append('결과가 표시된다.')
    decisions['S1-F0'] = 'not_required'
    assert a.audit(TEXT, changed) == []
    assert m.requests[-1][0]['disputed_fact_ids'] == ['S1-F0']
    second = condition_records(next(iter(a.inventories.values())))
    assert second[0] == first[0] and second[1]['disposition'] == 'other'
    assert next(iter(a.classification_revisions.values())) == {'S0-F0', 'S1-F0'}
    assert b.remaining == 3 and len(m.requests) == 5
    # A later conflicting classification of a previously adjudicated fact
    # must not restart the full inventory or silently change its identity.
    changed['release_scope']['features'][0]['done_criteria'].append('처리 결과를 기록한다.')
    decisions['S0-F0'] = 'covered'
    with pytest.raises(ModelError) as err:
        a.audit(TEXT, changed)
    assert 'completion_classification_disagreement' in err.value.issues
    assert condition_records(next(iter(a.inventories.values()))) == second
    assert b.remaining == 3 and len(m.requests) == 6


@pytest.mark.parametrize('fault', ['claim', 'quotes', 'wrong_scope', 'unrelated'])
def test_forward_only_reclassification_cannot_replace_original_source_inventory(fault):
    inv = make_inventory(dispositions=('required', 'required'))
    # A second fact in the same source row must be immutable as well.
    inv.segments[0].facts.append(SourceCondition(claim='별도 조건', disposition='other', feature_ids=[],
        quotes=[review_segments(TEXT)[0]], reason='보존할 기존 사실'))
    facts = condition_records(inv)
    reply = CompletionCoverageReview(checks=[make_receipt(facts[0], 'not_required'),
        make_receipt(facts[1], 'not_required'), make_receipt(facts[2], 'covered')])
    def bad(p):
        revised = classify_as_other(p)
        if fault == 'claim': revised.segments[0].facts[0].claim += ' 다른 사실'
        elif fault == 'quotes': revised.segments[0].facts[0].quotes = ['작업자는']
        elif fault == 'wrong_scope': revised.segments.append(inv.segments[1].model_copy(deep=True))
        else: revised.segments[0].facts[1].reason = '변경된 관계없는 사실'
        return revised
    m = ScopedAdapter(inv, reply, reclassify=bad)
    a = CompletionAuditor(m, budget=RecoveryBudget(1))
    with pytest.raises(ModelError): a.audit(TEXT, DOC)
    assert not a.reviews and next(iter(a.inventories.values())) == inv
    assert len(m.requests) == 3


def additional(fact, *, same_claim=True, decision='missing'):
    condition = SourceCondition(claim=fact['claim'] if same_claim else '별도로 확인할 결과 표시',
        disposition='required', feature_ids=['FEAT-001'], quotes=list(fact['quotes']), reason='원문에서 확인된 조건')
    rec = dict(fact, fact_id='E0', claim=condition.claim, feature_ids=condition.feature_ids, disposition='required')
    return SupplementalCondition(source_ref=fact['source_ref'], condition=condition,
                                 check=make_receipt(rec, decision))


def test_exact_additional_fact_routes_to_independent_mapping_not_duplicate_inventory():
    inv = make_inventory(dispositions=('other', 'required'))
    inv.segments[0].facts[0].feature_ids = []
    facts = condition_records(inv)
    raw = CompletionCoverageReview(checks=[make_receipt(facts[0], 'not_required'), make_receipt(facts[1], 'covered')],
                                   additional_conditions=[additional(facts[0])])
    before = raw.model_copy(deep=True)
    def map_it(p):
        assert p['disputed_fact_ids'] == p['mapping_disputed_fact_ids'] == ['S0-F0']
        rows = deepcopy(p['classification_scope'])
        rows[0]['facts'][0].update(disposition='required', feature_ids=['FEAT-001'])
        return CompletionInventory(segments=rows)
    m = ScopedAdapter(inv, raw, reclassify=map_it)
    a = CompletionAuditor(m, budget=RecoveryBudget(2)); context = {}
    result = a.audit(TEXT, DOC, context=context)
    assert [(p['fact_id'], p['feature_ids']) for p in result] == [('S0-F0', ['FEAT-001'])]
    assert set(context) == {'S0-F0', 'S1-F0'} and len(m.requests) == 3
    assert context['S0-F0']['receipt']['decision'] == 'missing'
    assert len(condition_records(next(iter(a.inventories.values())))) == 2
    assert raw == before


@pytest.mark.parametrize('disposition', ['withdrawn', 'undecided', 'required'])
def test_existing_protected_fact_cannot_be_reintroduced_as_additional(disposition):
    inv = make_inventory(dispositions=(disposition, 'required'))
    if disposition != 'required': inv.segments[0].facts[0].feature_ids = []
    facts = condition_records(inv)
    raw = CompletionCoverageReview(checks=[make_receipt(facts[0], 'covered' if disposition == 'required' else 'not_required'),
        make_receipt(facts[1], 'covered')], additional_conditions=[additional(facts[0])])
    m = ScopedAdapter(inv, raw)
    a = CompletionAuditor(m, budget=RecoveryBudget(0))
    with pytest.raises(ModelError): a.audit(TEXT, DOC)
    assert not a.reviews and next(iter(a.inventories.values())) == inv
    assert len(m.requests) == 2


def test_discovered_distinct_condition_must_be_reviewed_again_on_new_candidate():
    inv = make_inventory(dispositions=('required', 'required'))
    facts = condition_records(inv)
    new = additional(facts[0], same_claim=False)
    phase = 'discover'
    def respond(p):
        current = p['source_conditions']
        checks = [make_receipt(f, 'covered', p['candidate_requirements']) for f in current
                  if not (phase == 'omit' and f['fact_id'] == 'S0-F1')]
        return CompletionCoverageReview(checks=checks, additional_conditions=[new] if phase == 'discover' else [])
    m = ScopedAdapter(inv, respond)
    a = CompletionAuditor(m, budget=RecoveryBudget(0)); ctx = {}
    assert [r['fact_id'] for r in a.audit(TEXT, DOC, context=ctx)] == ['E0']
    assert ctx['E0']['receipt']['decision'] == 'missing'
    retained = condition_records(next(iter(a.inventories.values())))
    assert [r['fact_id'] for r in retained] == ['S0-F0', 'S0-F1', 'S1-F0']
    assert retained[0] == facts[0] and retained[2] == facts[1]
    changed = deepcopy(DOC)
    changed['release_scope']['features'][0]['done_criteria'].append('결과 표시')
    phase = 'omit'
    with pytest.raises(ModelError) as err:
        a.audit(TEXT, changed, context=ctx)
    assert 'completion_coverage_receipts_incomplete' in err.value.issues and not ctx
    assert condition_records(next(iter(a.inventories.values()))) == retained
    phase = 'confirm'
    assert a.audit(TEXT, changed, context=ctx) == []
    assert set(ctx) == {'S0-F0', 'S0-F1', 'S1-F0'}
    assert ctx['S0-F1']['receipt']['decision'] == 'covered'
    assert len([p for p in m.requests if p[2] is CompletionInventory]) == 1


def test_final06_exact_discovery_keeps_identity_without_merging_paraphrases(final06_case):
    x = final06_case
    candidate, report = inspect_candidate(x.t, ProjectState(), StructuredDraft.model_validate(x.f['initial']),
                                           Source(x.text), 0, len(x.text))
    assert not report.issues
    doc = x.t.export(candidate.state)
    raw = CompletionCoverageReview.model_validate(x.f['completion']['review'])
    facts = condition_records(x.inventory)
    old = raw.model_copy(deep=True)
    assert len(raw.additional_conditions) == 2
    routed = _route_exact_additional_conflicts(raw, facts, x.segments, features(doc))
    assert raw == old
    assert [(r.check.fact_id, r.source_ref) for r in routed.additional_conditions] == [('E0', 129)]
    assert next(c for c in routed.checks if c.fact_id == 'S125-F0').decision == 'missing'
    assert not receipt_errors(routed, facts, x.segments, features(doc), allow_classification_disputes=True, allow_feature_disputes=True)
    # Same source quote but a differently phrased claim is not silently merged.
    assert next(c for c in routed.checks if c.fact_id == 'S129-F0').decision == 'not_required'
    # This new source classification response is simulated, not recorded API output.
    def map_it(p):
        assert p['disputed_fact_ids'] == ['S125-F0']
        rows = deepcopy(p['classification_scope'])
        rows[0]['facts'][0].update(disposition='required', feature_ids=['FEAT-001'])
        return CompletionInventory(segments=rows)
    m = ScopedAdapter(x.inventory, raw, reclassify=map_it)
    ctx = {}; a = CompletionAuditor(m, budget=RecoveryBudget(3))
    problems = a.audit(x.text, doc, context=ctx)
    assert any(p['fact_id']=='S125-F0' and p['decision']=='missing' for p in problems)
    assert any(p['fact_id']=='E0' and p['source_ref']==129 for p in problems)
    retained = {f['fact_id']:f for f in condition_records(next(iter(a.inventories.values())))}
    assert retained['S129-F1']['quotes'] == retained['S129-F0']['quotes']
    assert all(retained[f['fact_id']] == f for f in facts if f['fact_id'] != 'S125-F0')
    assert 'S129-F1' not in ctx  # no invented same-candidate independent coverage
