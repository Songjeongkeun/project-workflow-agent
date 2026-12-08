"""FINAL04 decoded recording replay and isolated historical candidate checks.

The old run uses 20 responses, with merged extraction and reconstructed
completion inventory. New requests cannot consume a mismatched response.
A full historical accuracy response on the new partial-retry request is
explicitly a counterfactual, permitted by the new full-response fallback.
No real API calls. Not a test of the historical provider wire payloads.
"""
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template
from extraction.completion_coverage import CompletionCoverageReview, CompletionInventory
from extraction.semantic_correction import actual_changes
from extraction.semantic_reviewer import REVIEW_SCHEMAS, recheck_errors
from extraction.semantic_validator import apply_assessments, assessment_errors
from extraction.structured_candidate import apply_patch, inspect_candidate
from extraction.structured_contracts import (AccuracyVerdict, IssueAuditVerdict, RecheckVerdict,
    SemanticIssue, StructuredDraft, StructuredPatch, StructuredVerdict, issue_id)
from extraction.structured_initial import ingest_initial

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def case():
    f = json.loads((ROOT/'tests/fixtures/gpt_final04_full_replay.json').read_text(encoding='utf8'))
    assert hashlib.sha256(f['source'].encode()).hexdigest() == f['source_sha256']
    return SimpleNamespace(f=f, t=Template(ROOT/'templates/planning-template.json'),
                           source=Source(f['source']), segments=review_segments(f['source']))


class NewRequest(BaseException):
    """Stop outside the production recovery loop: no matching recorded reply."""


class Replay:
    supports_partitioned_initial = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = True
    supports_completion_binding_audit = False

    def __init__(self, case, *, modern, full_retry_simulation=False):
        self.case = case
        self.supports_separate_review_recovery = modern
        self.supports_independent_semantic_recovery = modern
        self.full_retry_simulation = full_retry_simulation
        self.pending = list(case.f['replies'])
        self.calls = []
        self.divergence = None
        self.simulated = []
        self.rechecks = []

    def stop(self, phase, payload, reason):
        self.divergence = (phase, deepcopy(payload), reason)
        raise NewRequest(reason)

    def pop(self, phase, schema, payload):
        self.calls.append(phase)
        if not self.pending or self.pending[0]['phase'] != phase:
            self.stop(phase, payload, 'new stage sequence')
        entry = self.pending[0]
        if payload.get('retry_field_indices'):
            if not self.full_retry_simulation:
                self.stop(phase, payload, 'new partial accuracy request')
            self.simulated.append(entry['line'])
        if phase == 'recheck':
            idx = {86: 0, 107: 1, 127: 2, 185: 3}[entry['line']]
            if payload['previous_changes'] != self.case.f['patch_candidates'][idx]['changes']:
                self.stop(phase, payload, 'candidate changes differ')
            self.rechecks.append(entry['line'])
        self.pending.pop(0)
        return schema.model_validate(entry['response'])

    def structured_extract(self, p):
        self.calls.append('extract_'+p['extraction_part'])
        return StructuredDraft.model_validate({'fields': [f for f in self.case.f['initial']['fields'] if f['path'] in p['fields']]})

    def structured_review(self, p):
        return self.pop(p['review_phase'], REVIEW_SCHEMAS[p['review_phase']], p)

    def structured_correct(self, p):
        return self.pop('correct', StructuredPatch, p)

    def completion_inventory(self, p):
        return self.pop('inventory', CompletionInventory, p)

    def review_completion_coverage(self, p):
        return self.pop('completion', CompletionCoverageReview, p)


def run(case, model, budget, events):
    return ingest_initial(SimpleNamespace(model=model, template=case.t, fields=case.t.fields),
                          ProjectState(), case.source.text, 'equipment.txt', budget=budget,
                          trace=lambda e,d: events.append((e,d)))


def test_final04_current_recording_stops_at_new_scoped_request(case):
    from providers.gpt.adapter import GPTExtractor
    assert GPTExtractor.supports_separate_review_recovery
    assert GPTExtractor.supports_independent_semantic_recovery
    m = Replay(case, modern=True)
    b, events = RecoveryBudget(), []
    with pytest.raises(NewRequest, match='new partial accuracy request'):
        run(case, m, b, events)
    assert m.divergence[1]['retry_field_indices'] == [25]
    assert m.calls == ['extract_core','extract_dependent','coverage','accuracy','accuracy']
    assert b.remaining == 5 and b.review_remaining == 2
    assert not m.simulated


def test_final04_full_retry_counterfactual_preserves_budget(case):
    m = Replay(case, modern=True, full_retry_simulation=True)
    b, events = RecoveryBudget(), []
    with pytest.raises(NewRequest, match='new stage sequence'):
        run(case, m, b, events)
    assert m.simulated == [42]
    assert m.divergence[0] == 'adjudicate' and m.pending[0]['phase'] == 'inventory'
    assert b.remaining == 5 and b.review_remaining == 1


@pytest.fixture(scope='module')
def final_candidate(case):
    t, source, base = case.t, case.source, ProjectState()
    before, report = inspect_candidate(t, base, StructuredDraft.model_validate(case.f['initial']), source, 0, len(source.text))
    assert not report.problems
    draft = report.normalized
    for p in case.f['patch_candidates'][:3]:
        before, report = inspect_candidate(t, base, apply_patch(draft, StructuredPatch.model_validate(p['patch'])), source, 0, len(source.text))
        assert not report.problems and actual_changes(draft, report.normalized) == p['changes']
        draft = report.normalized
    assert t.export(before.state) == case.f['old_final']
    last = case.f['patch_candidates'][-1]
    after, report = inspect_candidate(t, base, apply_patch(draft, StructuredPatch.model_validate(last['patch'])), source, 0, len(source.text))
    assert not report.problems and actual_changes(draft, report.normalized) == last['changes']
    return SimpleNamespace(before=before, draft=draft, after=after, after_draft=report.normalized, changes=last['changes'])


def review_reply(case, line, cls):
    return cls.model_validate(next(r['response'] for r in case.f['replies'] if r['line']==line))


def test_final04_three_historical_false_classifications_clear(case, final_candidate):
    c = final_candidate
    a = review_reply(case, 145, AccuracyVerdict)
    audit = review_reply(case, 153, IssueAuditVerdict)
    assert [issue_id(i) for i in a.issues] == [x.issue_id for x in audit.assessments]
    assert len(a.issues) == 3
    assert not assessment_errors(audit, a.issues, case.source.text, case.t, c.draft, c.before.state)
    result = apply_assessments(audit, StructuredVerdict(valid=False, issues=a.issues), case.t, c.draft, c.before.state, case.segments)
    assert result.valid and not result.issues


@pytest.mark.parametrize('mutation',['wrong_claim','unrelated_source'])
def test_final04_false_positive_cannot_be_cleared_without_exact_evidence(case, final_candidate, mutation):
    c = final_candidate
    a = review_reply(case, 145, AccuracyVerdict)
    audit = review_reply(case, 153, IssueAuditVerdict)
    if mutation == 'wrong_claim':
        audit.assessments[0].current_claim = '직원은 다른 직원의 예약을 승인할 수 있다.'
    else:
        audit.assessments[0].source_indices = [0]
        audit.assessments[0].source_claim = case.segments[0]
    result = apply_assessments(audit, StructuredVerdict(valid=False, issues=a.issues), case.t, c.draft, c.before.state, case.segments)
    assert not result.valid and len(result.issues) == 1
    assert issue_id(result.issues[0]) == issue_id(a.issues[0])


def test_final04_last_candidate_preserves_all_original_criteria(case, final_candidate):
    c = final_candidate
    before = case.t.export(c.before.state)['release_scope']['features']
    after = case.t.export(c.after.state)['release_scope']['features']
    assert [len(f['done_criteria']) for f in before] == [9,5,8,7,6]
    assert [len(f['done_criteria']) for f in after] == [10,5,8,7,6]
    assert all(new['done_criteria'][:len(old['done_criteria'])] == old['done_criteria'] for old,new in zip(before,after,strict=True))
    assert after[0]['done_criteria'][-1] == '직원은 등록된 장비 목록에서 장비 코드를 선택한다.'
    # The remaining historical gap and only its matching receipt. Filtering
    # the three already-adjudicated findings is an explicit hypothetical reply,
    # not a new recorded review or proof of a final successful full review.
    issue = SemanticIssue.model_validate(case.f['prior_final_issues'][-1])
    raw = review_reply(case, 185, RecheckVerdict)
    resolved = [x for x in raw.issue_checks if x.status == 'resolved']
    assert len(resolved) == 1
    issue._stable_id = resolved[0].issue_id
    raw.issue_checks = resolved
    assert not recheck_errors(raw, [issue], c.changes, case.source.text, case.t, c.after_draft,
                              c.after.state, previous_draft=c.draft, previous_state=c.before.state)
