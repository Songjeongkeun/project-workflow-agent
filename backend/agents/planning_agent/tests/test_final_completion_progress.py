"""FINAL05: replay the recorded decoded responses, then test hypothetical follow-ups.
No API calls, environment keys, or hard-coded case logic in production.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState
from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview, condition_records
from extraction.semantic_correction import actual_changes
from extraction.semantic_reviewer import REVIEW_SCHEMAS, SemanticReviewer
from extraction.semantic_validator import new_change_errors, verified_final_completion_gaps
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (
    RecheckVerdict, SemanticIssue, SemanticTarget, StructuredDraft, StructuredField,
    StructuredPatch, StructuredVerdict,
)
from extraction.structured_initial import ingest_initial

ROOT = Path(__file__).resolve().parents[1]
C = 'release_scope.features.done_criteria'
# A hypothetical, explicit-source follow-up; this is not a new provider reply.
OWN_VIEW = '직원은 자신의 예약 내역만 조회할 수 있고, 장비 관리자는 전체 예약 내역을 조회할 수 있다.'


@pytest.fixture(scope='module')
def recorded():
    f = json.loads((ROOT/'tests/fixtures/gpt_final05_completion_replay.json').read_text(encoding='utf8'))
    text = json.loads((ROOT/'tests/fixtures/gpt_mixed_progress_v7_replay.json').read_text(encoding='utf8'))['source']
    assert sha256(text.encode()).hexdigest() == f['source_sha256']
    groups = {}
    for fact in f['inventory']:
        groups.setdefault(fact['source_ref'], []).append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inventory = CompletionInventory(segments=[{'source_ref':i,'facts':facts} for i,facts in sorted(groups.items())])
    assert condition_records(inventory) == f['inventory']
    template = Template(ROOT/'templates/planning-template.json')
    return SimpleNamespace(f=f,text=text,t=template,inventory=inventory,segments=review_segments(text))


class Replay:
    supports_partitioned_initial = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = True
    supports_completion_binding_audit = False

    def __init__(self, case, followup='unavailable'):
        self.x = case
        self.pending = list(case.f['replies'])
        self.calls = []
        self.followup = followup
        self.followup_payload = None

    def pop(self, stage, schema):
        self.calls.append(stage)
        assert self.pending and self.pending[0]['stage'] == stage, (stage, self.pending[0]['stage'] if self.pending else None)
        return schema.model_validate(self.pending.pop(0)['response'])

    def structured_extract(self, p):
        self.calls.append('extract_'+p['extraction_part'])
        return StructuredDraft.model_validate({'fields':[f for f in self.x.f['initial']['fields'] if f['path'] in p['fields']]})

    def completion_inventory(self, p):
        self.calls.append('inventory')
        return self.x.inventory.model_copy(deep=True)

    def review_completion_coverage(self, p):
        if self.pending:
            return self.pop('completion', CompletionCoverageReview)
        self.calls.append('synthetic_completion')
        r = CompletionCoverageReview.model_validate(self.x.f['replies'][-1]['response'])
        if self.followup == 'still_missing':
            return r
        active = {f['id']: f for f in p['candidate_requirements']['release_scope']['features']}
        for c in r.checks:
            if c.decision == 'missing':
                assert c.missing_feature_ids == ['FEAT-005']
                from extraction.completion_coverage import CriterionBinding
                values = active['FEAT-005']['done_criteria']
                c.bindings.append(CriterionBinding(feature_id='FEAT-005',
                    criterion_index=values.index(OWN_VIEW),criterion_quote=OWN_VIEW))
                c.missing_feature_ids = []
                c.decision = 'covered'
                c.reason = '모의 후속 판정: 본인 내역 조회와 관리자 전체 내역 조회가 명시됨'
        return r

    def structured_review(self, p):
        phase = p['review_phase']
        if self.pending:
            return self.pop(phase, REVIEW_SCHEMAS[phase])
        assert self.followup != 'unavailable'
        self.calls.append('synthetic_'+phase)
        if phase == 'recheck':
            return RecheckVerdict(valid=True,issues=[],issue_checks=[
                {'issue_id':i['issue_id'],'status':'resolved','locations':[],
                 'reason':'모의 후속 검토: 원문과 새 조회 조건 대조'} for i in p['previous_issues']],
                change_checks=[{'path':c['path'],'local_key':c['local_key'],
                    'status':'unsupported' if self.followup=='unsupported' else 'supported',
                    'source_indices':[51,95],'reason':'모의 후속 검토: 실제 변경 확인'}
                    for c in p['previous_changes']])
        if self.followup == 'final_failure':
            raise ModelError('synthetic final review failed',kind='request_rejected')
        # The prior full review remains structurally applicable: the additional
        # criterion does not change field indices or remove any covered value.
        reply=next(r['response'] for r in reversed(self.x.f['replies']) if r['stage']==phase)
        return REVIEW_SCHEMAS[phase].model_validate(reply)

    def structured_correct(self, p):
        if self.pending:
            return self.pop('correct', StructuredPatch)
        self.calls.append('followup')
        self.followup_payload = deepcopy(p)
        if self.followup == 'unavailable':
            # The historical recording ends here. Do not invent a successful API reply.
            raise ModelError('recording ends before a new correction response', kind='request_rejected')
        assert self.calls.count('followup') == 1
        target=p['repair_targets'][0]
        value=OWN_VIEW if self.followup!='unsupported' else '직원은 다른 직원의 예약 내역도 조회할 수 있다.'
        return StructuredPatch(upsert=[StructuredField(path=target['path'],local_key=target['local_key'],
            mode='append',value=[value],quotes=[self.x.segments[i] for i in target['source_indices']])])


def run(case, model, *, budget=None, trace=None):
    budget = RecoveryBudget() if budget is None else budget
    result = ingest_initial(SimpleNamespace(model=model,template=case.t,fields=case.t.fields),
        ProjectState(),case.text,'equipment.txt',trace=trace,budget=budget)
    return result,budget


@pytest.fixture(scope='module')
def observed(recorded):
    x=recorded;model=Replay(x);events=[];captures=[]
    def observe(previous, checked, changes, template, before, after, **kwargs):
        bad=new_change_errors(previous,checked,changes,template,before,after,**kwargs)
        if verified_final_completion_gaps(checked,after,kwargs['segments']):
            captures.append((previous,checked,changes,before,after,bad))
        return bad
    with patch('extraction.semantic_coordinator.new_change_errors',side_effect=observe):
        result,budget=run(x,model,trace=lambda e,d:events.append((e,d)))
    return SimpleNamespace(model=model,events=events,result=result,budget=budget,captures=captures)


def test_actual_final05_keeps_all_verified_appends_and_only_two_gaps(recorded, observed):
    x=recorded;model,events,result,budget=observed.model,observed.events,observed.result,observed.budget
    assert not model.pending and model.calls.count('followup') == 1
    assert len(model.calls) == 23  # 22 historical decoded responses, one unrecorded follow-up attempt
    assert budget.remaining == 0 and budget.final_completion_repair_used
    accepted=[d for e,d in events if e=='structured_initial_semantic_patch']
    assert len(accepted)==2 and accepted[-1]['changes']==x.f['last_diff']
    assert accepted[-1]['remaining_issues']==[i['description'] for i in x.f['last_issues']['issues']]
    assert len(accepted[-1]['remaining_issues'])==2
    assert model.followup_payload['repair_targets']==[{'path':C,'local_key':'예약 내역 조회','action':'upsert','source_indices':[51,95]}]
    exported=x.t.export(result.state)
    before=x.f['old_final'];old={f['name']:f['done_criteria'] for f in before['release_scope']['features']}
    for f in exported['release_scope']['features']:
        assert f['done_criteria'][:len(old[f['name']])]==old[f['name']]
    assert sum(len(f['done_criteria']) for f in exported['release_scope']['features'])==49
    assert exported['policies']==before['policies']
    assert result.review_blocked and not result.source_review_verified and result.state.assessment_pending
    assert Source(x.text).digest not in result.state.documents
    assert not any(e=='structured_initial_accepted' for e,d in events)


def test_old_rejection_on_same_recorded_responses(recorded):
    # Disable only the new proof-based exception: the old rejection and stored
    # requirements must be reproduced on exactly the same recorded replies.
    x=recorded;model=Replay(x);events=[]
    with patch('extraction.semantic_validator.verified_final_completion_gaps',return_value=False), \
         patch('extraction.semantic_coordinator.verified_final_completion_gaps',return_value=False):
        result,budget=run(x,model,trace=lambda e,d:events.append((e,d)))
    assert not model.pending and len(model.calls)==22
    assert budget.remaining==0 and not budget.final_completion_repair_used
    assert x.t.export(result.state)==x.f['old_final']
    assert result.review_blocked and not result.source_review_verified
    assert [d for e,d in events if e=='structured_semantic_patch_rejected'][-1]['reason']=='new_changed_field_error'


@pytest.mark.parametrize('fault',['no_receipt','changed_candidate','changed_source','changed_issue','ordinary_error',
    'unverified_gap','held_target','deleted_criterion','unrelated_field_change','missing_evidence','partial_diff'])
def test_final_append_never_waives_real_or_unproven_regressions(recorded,observed,fault):
    x=recorded;previous,checked,changes,before,after,bad=observed.captures[-1]
    assert not bad and len(checked.issues)==2
    previous=previous.model_copy(deep=True);checked=checked.model_copy(deep=True)
    before=before.model_copy(deep=True);after=after.model_copy(deep=True);segments=x.segments.copy()
    if fault=='no_receipt':checked._final_completion_proof=None
    elif fault=='changed_candidate':
        next(f for f in before.fields if f.path=='overview.summary').value='다른 후보'
        next(f for f in after.fields if f.path=='overview.summary').value='다른 후보'
    elif fault=='changed_source':segments.append('다른 원문')
    elif fault=='changed_issue':checked.issues[0].description+=' 변형'
    elif fault=='ordinary_error':
        issue=checked.issues[0].model_copy(deep=True);issue.kind='regression';checked.issues.append(issue)
    elif fault=='unverified_gap':checked.issues[0]._completion_fact=None
    elif fault=='held_target':
        from extraction.structured_contracts import hold_issue
        checked.issues[0]=hold_issue(checked.issues[0],'보류')
    elif fault=='deleted_criterion':
        next(f for f in after.fields if f.path==C and f.local_key=='예약 내역 조회').value.pop(0)
    elif fault=='unrelated_field_change':next(f for f in after.fields if f.path=='overview.summary').value='다른 후보'
    elif fault=='missing_evidence':next(f for f in after.fields if f.path==C and f.local_key=='예약 내역 조회').quotes=[]
    diff=actual_changes(before,after)
    if fault=='partial_diff':diff=diff[:-1]
    assert new_change_errors(previous,checked,diff,x.t,before,after,segments=segments,strict=True)


def test_final_proof_is_internal_only(recorded,observed):
    _,checked,_,_,after,_=observed.captures[-1]
    assert verified_final_completion_gaps(checked,after,recorded.segments)
    raw=checked.model_dump(mode='json')
    assert '_final_completion_proof' not in raw
    assert not verified_final_completion_gaps(StructuredVerdict.model_validate(raw),after,recorded.segments)
    with pytest.raises(ValueError):StructuredVerdict.model_validate(dict(raw,_final_completion_proof=[]))


@pytest.mark.parametrize('fault', [
    None, 'nonfinal', 'wrong_candidate', 'wrong_source', 'incomplete_diff',
    'replacement', 'evidence_loss', 'same_row_change', 'unsupported', 'global_regression',
])
def test_mixed_final_audit_distinguishes_missing_criteria_from_damage(recorded, observed, fault):
    previous, pure, _, before, after, _ = observed.captures[-1]
    before, after = before.model_copy(deep=True), after.model_copy(deep=True)
    scope = {(target.path, target.local_key) for issue in pure.issues for target in issue.targets}
    path, key = next(iter(scope))
    segments = list(recorded.segments)
    policy = 'policies.behavior_and_state_changes'
    after.fields = [field for field in after.fields if field.path != policy]
    after.fields.append(StructuredField(path=policy, value=['별도 분류의 정책 설명'], quotes=[segments[0]]))
    criterion = next(f for f in after.fields if (f.path, f.local_key) == (path, key))
    ordinary = [SemanticIssue(kind='classification', description='정책 분류를 수정해야 함',
                              source_indices=[0], targets=[SemanticTarget(path=policy, action='upsert')])]
    if fault == 'replacement':
        criterion.value[0] = '기존 기준을 대체한 문장'
    elif fault == 'evidence_loss':
        previous_criterion = next(f for f in before.fields if (f.path, f.local_key) == (path, key))
        criterion.quotes.remove(previous_criterion.quotes[0])
    elif fault == 'same_row_change':
        before.fields = [f for f in before.fields if (f.path, f.local_key) != ('release_scope.features.name', key)]
    elif fault == 'unsupported':
        ordinary.append(SemanticIssue(kind='unsupported', description='추가된 기준 자체가 원문에 없음',
                                     source_indices=[0], targets=[SemanticTarget(path=path, local_key=key, action='upsert')]))
    elif fault == 'global_regression':
        ordinary.append(SemanticIssue(kind='regression', description='변경으로 기존 조건을 잃음'))
    general = StructuredVerdict(valid=False, issues=ordinary)
    candidate, report = inspect_candidate(recorded.t, ProjectState(), after, Source(recorded.text), 0, len(recorded.text))
    assert not report.problems
    reviewer = SemanticReviewer(object(), recorded.t, recorded.t.fields, recorded.text, 0, {}, RecoveryBudget(), None)

    def audit(source, document, *, verify_bindings, context):
        assert source == recorded.text and not verify_bindings
        problems = []
        for issue in pure.issues:
            fact, receipt = (issue._completion_fact[k] for k in ('fact', 'receipt'))
            context[fact['fact_id']] = issue._completion_fact
            problems.append(dict(fact, feature_ids=receipt['missing_feature_ids'],
                                 reason=receipt['reason'], decision='missing'))
        return problems

    with patch.object(reviewer.completion_auditor, 'audit', side_effect=audit):
        checked = reviewer.audit_completion(general, candidate, after, final=fault != 'nonfinal')
    assert not checked.valid
    assert sum(issue._completion_gap for issue in checked.issues) == len(pure.issues)
    assert not verified_final_completion_gaps(checked, after, segments)
    if fault == 'wrong_source':
        segments.append('다른 원문')
    elif fault == 'wrong_candidate':
        after.fields.append(StructuredField(path='overview.summary', value='다른 후보'))
    changes = actual_changes(before, after)
    if fault == 'incomplete_diff':
        changes = [change for change in changes if change['path'] != policy]
    bad = new_change_errors(previous, checked, changes, recorded.t, before, after, segments=segments, strict=True)
    if fault != 'incomplete_diff':
        assert any((policy, None) in affected for _, affected in bad)
    if fault is None:
        assert len(bad) == 1
    elif fault == 'global_regression':
        assert any(issue.kind == 'regression' and not affected for issue, affected in bad)
    elif fault == 'unsupported':
        assert any(issue.kind == 'unsupported' and (path, key) in affected for issue, affected in bad)
    else:
        assert any(issue._completion_gap for issue, _ in bad)


@pytest.mark.parametrize('outcome',['success','still_missing','unsupported','final_failure'])
def test_bounded_hypothetical_followup_requires_fresh_final_review(recorded,observed,outcome):
    x=recorded;model=Replay(x,followup=outcome);events=[]
    result,budget=run(x,model,trace=lambda e,d:events.append((e,d)))
    assert model.calls.count('followup')==1 and budget.remaining==0 and budget.final_completion_repair_used
    assert model.calls.count('synthetic_recheck')==1
    assert not model.pending
    if outcome=='success':
        assert result.source_review_verified and not result.review_blocked and not result.reviews
        assert Source(x.text).digest in result.state.documents
        assert model.calls[-4:]==['synthetic_recheck','synthetic_coverage','synthetic_accuracy','synthetic_completion']
        doc=x.t.export(result.state)
        feature=next(f for f in doc['release_scope']['features'] if f['id']=='FEAT-005')
        assert feature['done_criteria'][-1]==OWN_VIEW
        assert sum(len(f['done_criteria']) for f in doc['release_scope']['features'])==50
    else:
        assert not result.source_review_verified and result.review_blocked and result.reviews
        assert Source(x.text).digest not in result.state.documents
        assert x.t.export(result.state)==x.t.export(observed.result.state)
        assert not any(e=='structured_initial_accepted' for e,d in events)


def test_final_followup_allowance_is_shared_once(recorded,observed):
    x=recorded;model=Replay(x);budget=RecoveryBudget(final_completion_repair_used=True)
    result,budget=run(x,model,budget=budget)
    assert budget.remaining==0 and budget.final_completion_repair_used
    assert not model.pending and model.calls.count('followup')==0
    assert result.review_blocked and not result.source_review_verified
    assert x.t.export(result.state)==x.t.export(observed.result.state)
