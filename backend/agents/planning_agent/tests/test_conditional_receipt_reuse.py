"""CONSISTENCY01 actual recorded responses; no live API or invented success receipts."""
from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import CoverageTarget, IDENTITIES, ProjectState, Template
from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview, condition_records
from extraction.semantic_correction import actual_changes, build_correction_plan
from extraction.semantic_evidence import conditional_required_proof
from extraction.semantic_reviewer import (
    REVIEW_SCHEMAS, SemanticReviewer, accuracy_errors, combine_reviews, coverage_errors,
    normalize_conditional_accuracy_receipts, recheck_errors, retain_disputed_false_positives,
    coverage_ledger,
)
from extraction.semantic_validator import field_audit_errors
from extraction.structured_candidate import apply_patch, inspect_candidate
from extraction.structured_contracts import (
    AccuracyVerdict, CoverageVerdict, RecheckVerdict, StructuredDraft, StructuredPatch,
    StructuredVerdict, issue_id, issue_records,
)

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = 'data_rules.fields.required'
CRITERIA = 'release_scope.features.done_criteria'


class RecordedModel:
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = True

    def __init__(self, f, *, accuracy=0, recheck=0):
        self.f, self.accuracy, self.recheck, self.calls = f, accuracy, recheck, []
        groups = defaultdict(list)
        for fact in f['completion']['facts']:
            if fact['fact_id'].startswith('S'):
                groups[fact['source_ref']].append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
        self.inventory = CompletionInventory(segments=[{'source_ref':i,'facts':fs} for i,fs in sorted(groups.items())])
        assert condition_records(self.inventory) == [x for x in f['completion']['facts'] if x['fact_id'].startswith('S')]

    def structured_review(self, request):
        phase = request['review_phase']
        self.calls.append((phase, deepcopy(request)))
        if phase == 'accuracy':
            result = self.f['accuracy'][self.accuracy]
        elif phase == 'recheck':
            result = self.f['rechecks'][self.recheck]
        else:
            result = self.f['adjudication' if phase == 'adjudicate' else phase]
        return REVIEW_SCHEMAS[phase].model_validate(result)

    def completion_inventory(self, request):
        self.calls.append(('inventory', deepcopy(request)))
        return self.inventory.model_copy(deep=True)

    def review_completion_coverage(self, request):
        self.calls.append(('completion', deepcopy(request)))
        return CompletionCoverageReview.model_validate(self.f['completion']['review'])


@pytest.fixture(scope='module')
def recorded():
    f = json.loads((ROOT/'tests/fixtures/gpt_consistency01_conditional_replay.json').read_text(encoding='utf8'))
    source = Source(f['source']); assert source.digest == f['source_sha256']
    t = Template(ROOT/'templates/planning-template.json'); base = ProjectState()
    candidate, report = inspect_candidate(t, base, StructuredDraft.model_validate(f['initial']), source, 0, len(source.text))
    assert not report.issues
    draft = report.normalized
    after, report = inspect_candidate(t, base, apply_patch(draft, StructuredPatch.model_validate(f['patch'])), source, 0, len(source.text))
    assert not report.issues
    changes = actual_changes(draft, report.normalized)
    assert changes == f['changes']
    return f,source,t,base,candidate,draft,after,report.normalized,changes


def make_reviewer(x, **kw):
    f,source,t,*_ = x
    m = RecordedModel(f, **kw); budget = RecoveryBudget(5); events=[]
    reviewer = SemanticReviewer(m,t,t.fields,source.text,0,{'previous_context':'','identities':IDENTITIES},budget,lambda e,d: events.append((e,d)))
    return reviewer,m,budget,events


def original_previous(x, reviewer):
    f,_,_,_,candidate,draft,*_ = x
    prior=reviewer.audit_completion(StructuredVerdict.model_validate(f['prior_semantic']), candidate, draft)
    assert prior.model_dump(mode='json') == f['prior_normalized']
    assert {issue_id(i) for i in prior.issues} == {c['issue_id'] for c in f['rechecks'][0]['issue_checks']}
    return prior


def accuracy_normalized(x, n=0, *, state=None, coverage=None, raw=None, draft=None, text=None):
    f,source,t,_,candidate,old,*_ = x
    if coverage is None: coverage=CoverageVerdict.model_validate(f['coverage'])
    if raw is None: raw=AccuracyVerdict.model_validate(f['accuracy'][n])
    return normalize_conditional_accuracy_receipts(raw, coverage, source.text if text is None else text,
        t, old if draft is None else draft, candidate.state if state is None else state)


@pytest.mark.parametrize('n',[0,1])
def test_real_accuracy_receipts_reuse_existing_proof(recorded,n):
    x=recorded; f,s,t,_,candidate,draft,*_=x
    c=CoverageVerdict.model_validate(f['coverage']); raw=AccuracyVerdict.model_validate(f['accuracy'][n])
    snapshot=raw.model_dump(mode='json'); original=deepcopy(c)
    assert not coverage_errors(c,s.text,t,draft,candidate.state,coverage_only=True)
    assert conditional_required_proof(c.issues[0],s.text,review_segments(s.text),t,draft,candidate.state)[2:6] == (161,'R0005','예약 반려',48)
    if n==0: assert accuracy_errors(raw,c,s.text,t,draft,candidate.state)==['semantic_missing_check_unrepresented_location']
    else: assert raw.missing_checks[0].status=='confirmed'
    v=accuracy_normalized(x,n,coverage=c,raw=raw)
    assert v.missing_checks[0].status=='represented'
    assert v.missing_checks[0].locations==[CoverageTarget(path=CRITERIA,item='R0005')]
    assert not accuracy_errors(v,c,s.text,t,draft,candidate.state)
    assert not field_audit_errors(v,draft,t,candidate.state)
    assert v.issues==raw.issues and v.field_audit==raw.field_audit
    assert c==original and raw.model_dump(mode='json')==snapshot
    assert combine_reviews(c,v).issues==raw.issues


@pytest.mark.parametrize('n',[0,1])
def test_actual_accuracy_call_accepts_recorded_receipt_first_attempt(recorded,n):
    # The first accuracy response uses a different description/issue ID from
    # the retried response. No subsequent adjudication for that first ID was
    # recorded, so replay only its actual accuracy-call boundary here.
    f,s,t,_,candidate,draft,*_=recorded
    r,m,b,events=make_reviewer(recorded,accuracy=n)
    c=CoverageVerdict.model_validate(f['coverage'])
    request=dict(r.scoped_request(candidate,draft),verification_kind='initial',
                 missing_issues=issue_records(c.issues),coverage_ledger=coverage_ledger(c))
    def validate(v):
        return accuracy_errors(v,c,s.text,t,draft,candidate.state)+field_audit_errors(v,draft,t,candidate.state)
    result=r.call_review('accuracy',request,validate,normalize_receipt=lambda v:
        normalize_conditional_accuracy_receipts(v,c,s.text,t,draft,candidate.state))
    assert result.missing_checks[0].status=='represented'
    assert [p for p,_ in m.calls]==['accuracy'] and b.remaining==5
    assert not any(e=='model_stage_failure' for e,d in events)


@pytest.mark.parametrize('final',[False,True])
def test_full_review_replays_recorded_second_accuracy_and_actual_adjudication(recorded,final):
    x=recorded; f,s,t,_,candidate,draft,*_=x
    r,m,b,events=make_reviewer(x,accuracy=1)
    result=r.full_review(candidate,draft,final=final)
    previous_id=issue_id(CoverageVerdict.model_validate(f['coverage']).issues[0])
    assert [p for p,_ in m.calls]==['coverage','accuracy','adjudicate','inventory','completion']
    assert b.remaining==5
    assert not result.valid and len(result.issues)==46
    assert previous_id not in {issue_id(i) for i in result.issues}
    assert result.issues[0].kind=='unsupported' # actual incorrect data link retained
    assert len([i for i in result.issues if i._completion_gap])==45
    assert any(e=='structured_semantic_accuracy_conditional_proof' for e,d in events)
    entry=next(z for z in r.ledger if z['source_ref']==161)
    assert entry['disposition']=='represented' and not entry['issue_ids']
    plan=build_correction_plan(result,t,len(review_segments(s.text)),draft,candidate.state,scoped=True)
    assert (REQUIRED,'반려 사유','upsert') not in plan.allowed
    assert all(p['verification_kind']==('final' if final else 'initial') for phase,p in m.calls if phase in ('coverage','accuracy','adjudicate'))


@pytest.mark.parametrize('n',[0,1])
def test_real_failed_rechecks_reuse_proof_but_keep_other_findings(recorded,n):
    x=recorded; f,s,t,_,before,draft,after,new,changes=x
    r,m,b,events=make_reviewer(x,recheck=n); prior=original_previous(x,r)
    raw=RecheckVerdict.model_validate(f['rechecks'][n]); snapshot=raw.model_dump(mode='json')
    args=dict(previous_draft=draft,previous_state=before.state)
    expected_error=('semantic_recheck_false_positive_changed_location' if n==0 else 'semantic_recheck_false_positive_unrelated_evidence')
    assert recheck_errors(raw,prior.issues,changes,s.text,t,new,after.state,**args)==[expected_error]
    v=retain_disputed_false_positives(raw,prior.issues,s.text,t,new,after.state,**args)
    assert not recheck_errors(v,prior.issues,changes,s.text,t,new,after.state,**args)
    first=v.issue_checks[0]
    assert first.status=='false_positive' and first.locations==[CoverageTarget(path=CRITERIA,item='R0005')]
    assert v.issue_checks[1:]==raw.issue_checks[1:] and v.change_checks==raw.change_checks and v.issues==raw.issues
    assert raw.model_dump(mode='json')==snapshot
    assert not any(c['path']==REQUIRED for c in changes) # null->null never an applied correction
    result=r.recheck(after,new,changes,prior.issues,**args)
    assert [p for p,_ in m.calls]==['inventory','completion','recheck'] and b.remaining==5
    assert not result.valid and all(issue_id(i)!=first.issue_id for i in result.issues)
    assert any(i.kind=='classification' and 88 in i.source_indices for i in result.issues)
    assert any(e=='structured_semantic_recheck_conditional_proof' for e,d in events)


@pytest.mark.parametrize('fault',['unknown_id','duplicate','missing_receipt','empty_reason','wrong_row','unknown_row','wrong_path','extra_location','empty_location','confirmed_with_location'])
def test_accuracy_invalid_receipts_not_waived(recorded,fault):
    f,s,t,_,candidate,draft,*_=recorded
    c=CoverageVerdict.model_validate(f['coverage']); v=AccuracyVerdict.model_validate(f['accuracy'][0]); check=v.missing_checks[0]
    if fault=='unknown_id': check.issue_id='unknown'
    elif fault=='duplicate': v.missing_checks.append(check.model_copy(deep=True))
    elif fault=='missing_receipt': v.missing_checks=[]
    elif fault=='empty_reason': check.reason=' '
    elif fault=='wrong_row': check.locations[0].item='장비 코드'
    elif fault=='unknown_row': check.locations[0].item='R9999'
    elif fault=='wrong_path': check.locations[0].path='unknown'
    elif fault=='extra_location': check.locations.append(CoverageTarget(path=CRITERIA,item='R0005'))
    elif fault=='empty_location': check.locations=[]
    elif fault=='confirmed_with_location': check.status='confirmed'
    result=accuracy_normalized(recorded,coverage=c,raw=v)
    assert result is v
    # Wrong row could be a readable true value, but never normalized into this proof.
    if fault!='wrong_row': assert accuracy_errors(result,c,s.text,t,draft,candidate.state)


@pytest.mark.parametrize('fault',['missing_criterion','opposite_criterion','missing_quote','missing_link','wrong_source','wrong_target','unconditional_true','unconditional_false','unknown_required','ambiguous_source','deleted_data'])
def test_proof_failure_preserves_real_missing_issue(recorded,fault):
    f,s,t,_,candidate,draft,*_=recorded; state=candidate.state.model_copy(deep=True); text=s.text
    c=CoverageVerdict.model_validate(f['coverage']); v=AccuracyVerdict.model_validate(f['accuracy'][1]); i=c.issues[0]
    if fault=='missing_criterion': state.cells.pop(CRITERIA+'@R0005')
    elif fault=='opposite_criterion': state.cells[CRITERIA+'@R0005'].value=['반려 사유 없이 반려할 수 있다.']
    elif fault=='missing_quote': state.cells[CRITERIA+'@R0005'].evidence=[]
    elif fault=='missing_link': state.cells.pop('data_rules.fields.related_features@R0023')
    elif fault=='wrong_source': i.source_indices=[162]
    elif fault=='wrong_target': i.targets[0].path='data_rules.fields.purpose'
    elif fault.startswith('unconditional'):
        from core.planning_schema import Cell
        state.cells[REQUIRED+'@R0023']=Cell(value=fault=='unconditional_true',evidence=[])
    elif fault=='unknown_required': text=text.replace('필수 여부: 반려 시 필수','필수 여부: 미정')
    elif fault=='ambiguous_source': text=text.replace('필수 여부: 반려 시 필수','필수 여부: 반려 시 필수\n필수 여부: 선택')
    elif fault=='deleted_data': state.rows.pop('R0023')
    v.missing_checks[0].issue_id=issue_id(i)
    result=accuracy_normalized(recorded,state=state,coverage=c,raw=v,text=text)
    assert result is v and result.missing_checks[0].status=='confirmed'
    assert i in combine_reviews(c,result).issues


@pytest.mark.parametrize('fault',['removed_criterion','changed_criterion','removed_evidence','wrong_source','wrong_target','removed_link','deleted_data','unknown_id','empty_reason','invalid_location','bad_change_receipt'])
def test_active_recheck_cannot_claim_false_positive_without_exact_unchanged_proof(recorded,fault):
    f,s,t,_,before,draft,after,new,changes=recorded
    r,*_=make_reviewer(recorded); prior=original_previous(recorded,r)
    issues=[i.model_copy(deep=True) for i in prior.issues]; state=after.state.model_copy(deep=True)
    v=RecheckVerdict.model_validate(f['rechecks'][0]); check=v.issue_checks[0]
    if fault=='removed_criterion': state.cells.pop(CRITERIA+'@R0005')
    elif fault=='changed_criterion': state.cells[CRITERIA+'@R0005'].value=['반려 사유 없이 반려할 수 있다.']
    elif fault=='removed_evidence': state.cells[CRITERIA+'@R0005'].evidence=[]
    elif fault=='wrong_source': issues[0].source_indices=[162]; check.issue_id=issue_id(issues[0])
    elif fault=='wrong_target': issues[0].targets[0].path='data_rules.fields.purpose';check.issue_id=issue_id(issues[0])
    elif fault=='removed_link': state.cells.pop('data_rules.fields.related_features@R0023')
    elif fault=='deleted_data': state.rows.pop('R0023')
    elif fault=='unknown_id': check.issue_id='unknown'
    elif fault=='empty_reason': check.reason=' '
    elif fault=='invalid_location': check.locations[0].item='R9999'
    elif fault=='bad_change_receipt': v.change_checks.pop()
    kwargs=dict(previous_draft=draft,previous_state=before.state)
    result=retain_disputed_false_positives(v,issues,s.text,t,new,state,**kwargs)
    if fault!='bad_change_receipt': assert result is v
    assert recheck_errors(result,issues,changes,s.text,t,new,state,**kwargs)


def test_uncertain_is_reconciled_only_with_exact_independent_proof(recorded):
    f,s,t,_,candidate,draft,*_=recorded
    c=CoverageVerdict.model_validate(f['coverage']); raw=AccuracyVerdict.model_validate(f['accuracy'][1])
    raw.missing_checks[0].status='uncertain'
    assert accuracy_normalized(recorded,coverage=c,raw=raw).missing_checks[0].status=='represented'
    state=candidate.state.model_copy(deep=True); state.cells.pop(CRITERIA+'@R0005')
    v=accuracy_normalized(recorded,coverage=c,raw=raw,state=state)
    assert v is raw and v.missing_checks[0].status=='uncertain'
    held=combine_reviews(c,v).issues[0]
    assert held.kind=='missing' and not held.targets


def test_exact_proof_not_specific_to_equipment_or_rejection_names(recorded):
    f,s,t,base,*_=recorded
    def rename(value):
        if isinstance(value,str): return value.replace('예약','대여').replace('반려','거절').replace('사유','근거')
        if isinstance(value,dict): return {k:rename(v) for k,v in value.items()}
        if isinstance(value,list): return [rename(v) for v in value]
        return value
    source=Source(rename(s.text)); segments=review_segments(source.text)
    candidate,report=inspect_candidate(t,base,StructuredDraft.model_validate(rename(f['initial'])),source,0,len(source.text))
    assert not report.issues
    c=CoverageVerdict.model_validate(rename(f['coverage'])); raw=AccuracyVerdict.model_validate(rename(f['accuracy'][0]))
    proof=conditional_required_proof(c.issues[0],source.text,segments,t,report.normalized,candidate.state)
    assert proof and proof[1]=='거절 근거' and proof[4]=='대여 거절'
    check=raw.missing_checks[0]; check.issue_id=issue_id(c.issues[0]); check.locations[0].item=proof[0]
    v=normalize_conditional_accuracy_receipts(raw,c,source.text,t,report.normalized,candidate.state)
    assert v.missing_checks[0].locations==[CoverageTarget(path=CRITERIA,item=proof[3])]
    assert not accuracy_errors(v,c,source.text,t,report.normalized,candidate.state)
