"""Replay the actual FIX05 audit/repair and verify provider/common boundaries.

Only the post-wire response is replayed for coverage/inventory/correction; no
API, credentials, provider initialization or .env is needed. The optional next
repair below is explicitly synthetic, not a recorded successful GPT response.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState, CoverageTarget
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, StructuredVerdict,
    RecheckVerdict, AccuracyVerdict, SemanticIssue, SemanticTarget, DraftInspection, issue_id)
from extraction.structured_candidate import inspect_candidate, apply_patch
from extraction.semantic_reviewer import (SemanticReviewer, REVIEW_SCHEMAS, recheck_errors,
    retain_unapplied_resolutions, recheck_change_scope, retain_disputed_false_positives,
    retain_unproven_completion_findings, merge_recheck)
from extraction.semantic_correction import actual_changes, build_correction_plan, salvage_semantic_patch
from extraction.semantic_validator import (new_change_errors, append_only_completion_changes,
    append_only_completion_progress, field_audit_errors)
from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview, condition_records
from providers.gpt.adapter import GPTExtractor
from providers.gpt.response import normalize_accuracy_issue_indices, normalize_pending_recheck_validity
from providers.claude.adapter import ClaudeExtractor
from providers.gemini.adapter import GeminiExtractor

ROOT = Path(__file__).resolve().parents[1]
C = 'release_scope.features.done_criteria'
L = 'data_rules.fields.related_features'


@pytest.fixture(scope='module')
def case():
    f = json.loads((ROOT/'tests/fixtures/gpt_mixed_progress_v7_replay.json').read_text(encoding='utf8'))
    text = f['source']
    assert sha256(text.encode()).hexdigest() == f['source_sha256']
    t = Template(ROOT/'templates/planning-template.json')
    base, source, segments = ProjectState(), Source(text), review_segments(text)
    candidate, report = inspect_candidate(t, base, StructuredDraft.model_validate(f['initial']), source, 0, len(text))
    assert not report.issues
    draft = report.normalized
    groups = {}
    for fact in f['completion']['facts']:
        groups.setdefault(fact['source_ref'], []).append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inventory = CompletionInventory(segments=[{'source_ref': ref, 'facts': fs} for ref,fs in sorted(groups.items())])
    assert condition_records(inventory) == f['completion']['facts']
    receipt = CompletionCoverageReview.model_validate(f['completion']['review'])
    after, report = inspect_candidate(t, base, apply_patch(draft, StructuredPatch.model_validate(f['patch'])), source, 0, len(text))
    assert not report.issues
    new, changes = report.normalized, actual_changes(draft, report.normalized)
    assert changes == f['changes'] and len(changes) == 9
    return SimpleNamespace(f=f,text=text,t=t,base=base,source=source,segments=segments,
        candidate=candidate,draft=draft,after=after,new=new,changes=changes,inventory=inventory,receipt=receipt)


class RecordedGPT(GPTExtractor):
    """Exercise actual GPT adapter for accuracy/recheck, replay decoded other contracts."""
    def __init__(self, x, *, next_repair=False):
        self.x=x
        self.calls=[]
        self.events=[]
        self._usage_trace=lambda e,d:self.events.append((e,d))
        self.accuracy=list(x.f['accuracy'])
        self.next_repair=next_repair
        self.corrections=0
        self.rechecks=0
    def structured_review(self, payload):
        if payload['review_phase']=='coverage':
            self.calls.append('coverage')
            return REVIEW_SCHEMAS['coverage'].model_validate(self.x.f['coverage'])
        return super().structured_review(payload)
    def request(self, payload, prompt, response_format, *, review=False):
        phase=payload['review_phase']
        self.calls.append(phase)
        if phase=='accuracy':
            return response_format.model_validate(self.accuracy.pop(0))
        if phase=='adjudicate':
            return response_format.model_validate(self.x.f['adjudicate'])
        assert phase=='recheck'
        self.rechecks+=1
        if self.rechecks==1:
            return response_format.model_validate(self.x.f['rechecks'][0])
        assert self.next_repair and self.rechecks==2
        # Synthetic follow-up: explicitly acknowledge the actual remaining source
        # condition(s) only after the second patch has been applied.
        assert len(payload['previous_changes'])==1
        change=payload['previous_changes'][0]
        assert change['path']==C and change['before']['value'][-1]!=change['after']['value'][-1]
        refs=sorted({i for issue in payload['previous_issues'] for i in issue['source_indices']})
        return RecheckVerdict(valid=True,issues=[],issue_checks=[
            {'issue_id':i['issue_id'],'status':'resolved','locations':[],'reason':'모의 후속 교정: 실제 추가 조건 확인'}
            for i in payload['previous_issues']],change_checks=[
            {'path':change['path'],'local_key':change['local_key'],'status':'supported','source_indices':refs,'reason':'모의 검토: 원문과 기존 값 확인'}])
    def completion_inventory(self,payload):
        self.calls.append('inventory')
        return self.x.inventory.model_copy(deep=True)
    def review_completion_coverage(self,payload):
        self.calls.append('completion')
        return self.x.receipt.model_copy(deep=True)
    def structured_correct(self,payload):
        self.calls.append('correct')
        self.corrections+=1
        if self.corrections==1:
            return StructuredPatch.model_validate(self.x.f['raw_patch'])
        assert self.next_repair and self.corrections==2
        # The follow-up is constructed only from the remaining, already-authorized
        # criterion and exact original source. No production code special-cases it.
        assert len(payload['repair_targets'])==1
        target=payload['repair_targets'][0]
        assert target['path']==C and target['action']=='upsert'
        prior=StructuredDraft.model_validate(payload['previous_draft'])
        f=next(f for f in prior.fields if f.path==C and f.local_key==target['local_key'])
        assert len(f.value)==10  # first actual repair retained, not reset to two entries
        f=f.model_copy(deep=True)
        refs={n for issue in payload['correction_feedback'] for n in issue['source_indices']}
        assert len(refs)==1
        quote=self.x.segments[next(iter(refs))]
        f.value.append('신청 후 다음 화면은 예약 내역 화면이다.')
        if quote not in f.quotes:
            f.quotes.append(quote)
        return StructuredPatch(upsert=[f])


def payload():
    return {'previous_context':'','identities':{}}


@pytest.fixture(scope='module')
def replay(case):
    x=case
    model=RecordedGPT(x)
    budget=RecoveryBudget(5)
    reviewer=SemanticReviewer(model,x.t,x.t.fields,x.text,0,payload(),budget,None)
    prior=reviewer.review(x.candidate,x.draft)
    assert prior.model_dump(mode='json')==x.f['prior']
    assert len(prior.issues)==51 and sum(i._completion_gap for i in prior.issues)==46
    assert sum(bool(i._held_targets) for i in prior.issues)==1
    assert budget.remaining==5 and model.calls==['coverage','accuracy','adjudicate','inventory','completion']
    checked=reviewer.recheck(x.after,x.new,x.changes,prior.issues,previous_draft=x.draft,previous_state=x.candidate.state)
    assert checked.model_dump(mode='json')==x.f['merged']
    return SimpleNamespace(x=x,model=model,reviewer=reviewer,prior=prior,checked=checked)


def errors(r,draft=None,checked=None,changes=None):
    x=r.x;draft=x.new if draft is None else draft
    checked=r.checked if checked is None else checked
    changes=actual_changes(x.draft,draft) if changes is None else changes
    return new_change_errors(r.prior,checked,changes,x.t,x.draft,draft,segments=x.segments,strict=True)


def test_actual_accuracy_repair_matches_recorded_retry(case):
    x=case
    r=SemanticReviewer(RecordedGPT(x),x.t,x.t.fields,x.text,0,payload(),RecoveryBudget(5),None)
    p=r.scoped_request(x.candidate,x.draft)
    raw=AccuracyVerdict.model_validate(x.f['accuracy'][0])
    assert field_audit_errors(raw,x.draft,x.t,x.candidate.state)==['semantic_field_audit_issue_target_mismatch:66']
    snapshot=raw.model_dump(mode='json');events=[]
    result=normalize_accuracy_issue_indices(raw,p,trace=lambda e,d:events.append((e,d)))
    assert raw.model_dump(mode='json')==snapshot
    assert result.model_dump(mode='json')==x.f['accuracy'][1]
    assert events==[('gpt_accuracy_issue_indices_normalized',{'references':[{'field_index':66,'before':0,'after':1}]})]
    assert not field_audit_errors(result,x.draft,x.t,x.candidate.state)
    assert normalize_accuracy_issue_indices(result,p) is result


@pytest.mark.parametrize('adapter,corrected',[(GPTExtractor,True),(ClaudeExtractor,False),(GeminiExtractor,False)])
def test_accuracy_normalization_is_provider_specific(case,adapter,corrected):
    x=case; raw=AccuracyVerdict.model_validate(x.f['accuracy'][0]); model=adapter.__new__(adapter)
    r=SemanticReviewer(model,x.t,x.t.fields,x.text,0,payload(),RecoveryBudget(5),None)
    p=dict(r.scoped_request(x.candidate,x.draft),review_phase='accuracy')
    with patch.object(model,'request',return_value=raw) as call:
        result=model.structured_review(p)
    assert call.call_count==1
    assert result.model_dump(mode='json')==x.f['accuracy'][int(corrected)]


@pytest.mark.parametrize('fault',['missing_field','duplicate_status','wrong_review_index','duplicate_field','ambiguous_issue',
    'absent_issue','missing_other_receipt','wrong_target','multi_target','row_target','out_of_range','empty_indices',
    'multiple_indices','nonduplicate_pointer'])
def test_accuracy_normalizer_does_not_guess(case,fault):
    x=case;r=SemanticReviewer(RecordedGPT(x),x.t,x.t.fields,x.text,0,payload(),RecoveryBudget(5),None)
    p=r.scoped_request(x.candidate,x.draft);v=AccuracyVerdict.model_validate(x.f['accuracy'][0])
    receipt=next(a for a in v.field_audit.problems if a.field_index==66)
    if fault=='missing_field':p['current_draft'].pop()
    elif fault=='duplicate_status':v.field_audit.supported.append(66)
    elif fault=='wrong_review_index':p['current_draft'][66]['review_index']=65
    elif fault=='duplicate_field':p['current_draft'][65].update(path=p['current_draft'][66]['path'],local_key=p['current_draft'][66]['local_key'])
    elif fault=='ambiguous_issue':v.issues.append(v.issues[1].model_copy(deep=True))
    elif fault=='absent_issue':v.issues[1].targets=[]
    elif fault=='missing_other_receipt':v.field_audit.problems=[a for a in v.field_audit.problems if a.field_index!=84]
    elif fault=='wrong_target':v.issues[0].targets[0].local_key='missing row'
    elif fault=='multi_target':v.issues[1].targets.append(v.issues[0].targets[0].model_copy(deep=True))
    elif fault=='row_target':v.issues[1].targets[0].path='data_rules.fields'
    elif fault=='out_of_range':receipt.issue_indices=[999]
    elif fault=='empty_indices':receipt.issue_indices=[]
    elif fault=='multiple_indices':receipt.issue_indices=[0,1]
    elif fault=='nonduplicate_pointer':next(a for a in v.field_audit.problems if a.field_index==84).issue_indices=[2]
    assert normalize_accuracy_issue_indices(v,p) is v


def test_actual_mixed_repair_is_preserved_without_waiving_pending_gap(replay):
    r=replay;x=r.x
    assert not append_only_completion_changes(x.changes,x.draft,x.new,x.segments)
    assert append_only_completion_progress(x.changes,x.draft,x.new,x.segments)
    with patch('extraction.semantic_validator.append_only_completion_progress',append_only_completion_changes):
        assert len(errors(r))==1  # exact previous common-logic failure
    assert not errors(r)
    assert len(r.checked.issues)==2 and not r.checked.valid
    assert sum(i._completion_gap for i in r.checked.issues)==1
    assert sum(bool(i._pending_completion_overlap) for i in r.checked.issues)==1
    assert len({issue_id(i) for i in r.prior.issues}-{issue_id(i) for i in r.checked.issues})==50


@pytest.mark.parametrize('fault',['link_removed','link_replaced','link_reordered','duplicate_link','unknown_link',
    'lost_link_quote','fake_link_quote','link_mode','link_value','deleted_link','row_rename','feature_rename',
    'criterion_removed','criterion_replaced','criterion_quote_lost','unrelated_scalar','incomplete_diff'])
def test_mixed_proof_rejects_unsafe_mutations(replay,fault):
    r=replay;x=r.x;draft=x.new.model_copy(deep=True)
    original=next(c for c in x.changes if c['path']==L)
    field=next(f for f in draft.fields if f.path==L and f.local_key==original['local_key'])
    c=next(f for f in draft.fields if f.path==C and f.local_key==r.checked.issues[-1].targets[0].local_key)
    if fault=='link_removed':field.feature_keys.pop(0)
    elif fault=='link_replaced':field.feature_keys[0]='예약 반려'
    elif fault=='link_reordered':field.feature_keys[0],field.feature_keys[1]=field.feature_keys[1],field.feature_keys[0]
    elif fault=='duplicate_link':field.feature_keys.append(field.feature_keys[0])
    elif fault=='unknown_link':field.feature_keys.append('invalid')
    elif fault=='lost_link_quote':field.quotes.remove(original['before']['quotes'][0])
    elif fault=='fake_link_quote':field.quotes.append('원문에 없는 테스트 문자열')
    elif fault=='link_mode':field.mode='append'
    elif fault=='link_value':field.value=['예약 반려']
    elif fault=='deleted_link':draft.fields.remove(field)
    elif fault=='row_rename':next(f for f in draft.fields if f.path=='data_rules.fields.name' and f.local_key==field.local_key).value='다른 행'
    elif fault=='feature_rename':next(f for f in draft.fields if f.path=='release_scope.features.name' and f.local_key==field.feature_keys[0]).value='다른 기능'
    elif fault=='criterion_removed':c.value.pop(0)
    elif fault=='criterion_replaced':c.value[0]='원래와 다른 조건'
    elif fault=='criterion_quote_lost':c.quotes.pop(0)
    elif fault=='unrelated_scalar':next(f for f in draft.fields if f.path=='overview.summary').value='다른 설명'
    changes=actual_changes(x.draft,draft)
    if fault=='incomplete_diff':changes=changes[1:]
    assert not append_only_completion_progress(changes,x.draft,draft,x.segments)
    assert errors(r,draft,changes=changes)


@pytest.mark.parametrize('fault',['unsupported','uncertain','unrelated_source','missing_check'])
def test_mixed_repair_still_requires_independent_change_support(replay,fault):
    r=replay;x=r.x;raw=RecheckVerdict.model_validate(x.f['rechecks'][0])
    c=next(c for c in raw.change_checks if c.path==L)
    if fault in ('unsupported','uncertain'):c.status=fault
    elif fault=='unrelated_source':c.source_indices=[0]
    elif fault=='missing_check':raw.change_checks.remove(c)
    merged=merge_recheck(raw,r.prior.issues,x.changes,segments=x.segments)
    assert not any(i._pending_completion_overlap for i in merged.issues)
    assert errors(r,checked=merged)


@pytest.fixture(scope='module')
def partial(replay):
    r=replay;x=r.x
    plan=build_correction_plan(r.prior,x.t,len(x.segments),x.draft,x.candidate.state,scoped=True)
    with patch('extraction.semantic_validator.append_only_completion_progress',append_only_completion_changes):
        bad=errors(r)
    rejected=DraftInspection(x.new,[],[])
    for issue,targets in bad:
        rejected.add('semantic_change_regression:'+issue.description,sorted(targets,key=repr))
    _,candidate,report,deferred=salvage_semantic_patch(x.t,x.base,x.draft,StructuredPatch.model_validate(x.f['patch']),
        plan.allowed,r.prior,x.source,0,len(x.text),rejected)
    draft=report.normalized;changes=actual_changes(x.draft,draft)
    assert len(changes)==4 and all(c['path']==L for c in changes)
    assert len(deferred)==5 and all(p==C for p,_ in deferred)
    return SimpleNamespace(r=r,x=x,candidate=candidate,draft=draft,changes=changes)


def partial_payload(p):
    return p.r.reviewer.scoped_request(p.candidate,p.draft,p.changes,p.r.prior.issues)


def partial_errors(p,v):
    return recheck_errors(v,p.r.prior.issues,p.changes,p.x.text,p.x.t,p.draft,p.candidate.state,
                          previous_draft=p.x.draft,previous_state=p.x.candidate.state)


def partial_normalize(p,v):
    x=p.x
    v=retain_unapplied_resolutions(v,recheck_change_scope(p.r.prior.issues,p.changes,x.t,x.draft,p.draft))
    return retain_disputed_false_positives(v,p.r.prior.issues,x.text,x.t,p.draft,p.candidate.state,
                                          previous_draft=x.draft,previous_state=x.candidate.state)


@pytest.mark.parametrize('n',[1,2,3])
def test_recorded_partial_rechecks_keep_disputed_certified_gap_pending(partial,n):
    p=partial;raw=RecheckVerdict.model_validate(p.x.f['rechecks'][n]);snapshot=raw.model_dump(mode='json')
    assert 'semantic_recheck_false_positive_unrelated_evidence' in partial_errors(p,raw)
    normalized=normalize_pending_recheck_validity(raw,partial_payload(p))
    result=partial_normalize(p,normalized)
    assert not partial_errors(p,result)
    assert raw.model_dump(mode='json')==snapshot
    old=next(i for i in p.r.prior.issues if i._completion_gap and i.source_indices==[120])
    c=next(c for c in result.issue_checks if c.issue_id==issue_id(old))
    assert c.status=='unresolved' and not c.locations
    merged=merge_recheck(retain_unproven_completion_findings(result,p.r.prior.issues,p.x.t,p.draft,p.candidate.state),
                         p.r.prior.issues,p.changes,segments=p.x.segments)
    assert not merged.valid and issue_id(old) in {issue_id(i) for i in merged.issues}


@pytest.mark.parametrize('fault',['unknown_id','duplicate_id','missing_receipt','empty_reason','invalid_location','new_location','not_certified'])
def test_disputed_completion_does_not_waive_invalid_receipts(partial,fault):
    p=partial;v=RecheckVerdict.model_validate(p.x.f['rechecks'][1]);previous=[i.model_copy(deep=True) for i in p.r.prior.issues]
    old=next(i for i in previous if i._completion_gap and i.source_indices==[120]);c=next(c for c in v.issue_checks if c.issue_id==issue_id(old))
    if fault=='unknown_id':c.issue_id='unknown'
    elif fault=='duplicate_id':v.issue_checks.append(c.model_copy(deep=True))
    elif fault=='missing_receipt':v.issue_checks.pop(0)
    elif fault=='empty_reason':c.reason=' '
    elif fault=='invalid_location':c.locations=[CoverageTarget(path=C,item='R9999')]
    elif fault=='new_location':c.locations=[CoverageTarget(path='data_rules.fields.related_features',item='R9999')]
    elif fault=='not_certified':old._completion_gap=False
    result=retain_disputed_false_positives(v,previous,p.x.text,p.x.t,p.draft,p.candidate.state,
        previous_draft=p.x.draft,previous_state=p.x.candidate.state)
    assert result is v
    assert recheck_errors(result,previous,p.changes,p.x.text,p.x.t,p.draft,p.candidate.state,
        previous_draft=p.x.draft,previous_state=p.x.candidate.state)


@pytest.mark.parametrize('fault',['new_issues','all_resolved','unknown_id','duplicate_id','missing_receipt',
    'missing_change','unknown_change','empty_reason','unsupported_change','missing_change_evidence'])
def test_gpt_pending_validity_normalizer_never_hides_other_errors(partial,fault):
    p=partial;v=RecheckVerdict.model_validate(p.x.f['rechecks'][3]);req=partial_payload(p)
    if fault=='new_issues':v.issues=[p.r.prior.issues[0].model_copy(deep=True)]
    elif fault=='all_resolved':
        for c in v.issue_checks:c.status='resolved'
    elif fault=='unknown_id':v.issue_checks[0].issue_id='unknown'
    elif fault=='duplicate_id':v.issue_checks.append(v.issue_checks[0].model_copy(deep=True))
    elif fault=='missing_receipt':v.issue_checks.pop()
    elif fault=='missing_change':v.change_checks.pop()
    elif fault=='unknown_change':v.change_checks[0].local_key='unknown'
    elif fault=='empty_reason':v.issue_checks[0].reason=' '
    elif fault=='unsupported_change':v.change_checks[0].status='unsupported'
    elif fault=='missing_change_evidence':v.change_checks[0].source_indices=[]
    assert normalize_pending_recheck_validity(v,req) is v


@pytest.mark.parametrize('adapter,corrected',[(GPTExtractor,True),(ClaudeExtractor,False),(GeminiExtractor,False)])
def test_pending_flag_wire_normalization_is_gpt_only(partial,adapter,corrected):
    p=partial;raw=RecheckVerdict.model_validate(p.x.f['rechecks'][3]);model=adapter.__new__(adapter)
    with patch.object(model,'request',return_value=raw) as call:
        result=model.structured_review(dict(partial_payload(p),review_phase='recheck'))
    assert call.call_count==1 and result.valid==corrected and not raw.valid
    assert result.issue_checks==raw.issue_checks and result.change_checks==raw.change_checks


def test_actual_initial_review_and_repair_preserves_nine_changes_with_one_budget(case):
    from extraction.semantic_coordinator import review_and_repair
    x=case;model=RecordedGPT(x);budget=RecoveryBudget(1);events=[]
    result,notes=review_and_repair(SimpleNamespace(model=model,template=x.t,fields=x.t.fields),x.base,x.draft,x.candidate,
        x.source,0,len(x.text),payload(),budget,lambda e,d:events.append((e,d)))
    assert notes and budget.remaining==0
    assert result.state==x.after.state and result is not x.candidate
    assert model.calls==['coverage','accuracy','adjudicate','inventory','completion','correct','recheck']
    event=next(d for e,d in events if e=='structured_initial_semantic_patch')
    assert event['changes']==x.changes and len(event['remaining_issues'])==2
    assert not any(e=='structured_semantic_patch_rejected' for e,d in events)
    assert x.base==ProjectState()


@pytest.mark.parametrize('final_valid',[False,True])
def test_synthetic_next_repair_uses_preserved_candidate_and_requires_final_review(case,final_valid):
    from extraction.semantic_coordinator import review_and_repair
    x=case;model=RecordedGPT(x,next_repair=True);budget=RecoveryBudget(2);events=[];final_calls=[]
    original=SemanticReviewer.full_review
    def full(reviewer,candidate,draft,changes=(),previous_issues=(),*,final=False):
        if not final:
            return original(reviewer,candidate,draft,changes,previous_issues,final=final)
        final_calls.append((candidate,draft))
        # Explicitly synthetic final review; actual future GPT responses don't exist.
        if final_valid:return StructuredVerdict(valid=True,issues=[])
        return StructuredVerdict(valid=False,issues=[SemanticIssue(kind='missing',description='모의 전체 검토 미해결',source_indices=[0],targets=[])])
    with patch.object(SemanticReviewer,'full_review',full):
        result,notes=review_and_repair(SimpleNamespace(model=model,template=x.t,fields=x.t.fields),x.base,x.draft,x.candidate,
            x.source,0,len(x.text),payload(),budget,lambda e,d:events.append((e,d)))
    assert bool(notes) != final_valid
    assert budget.remaining==0 and len(final_calls)==1 and model.corrections==2
    assert [len(d['changes']) for e,d in events if e=='structured_initial_semantic_patch']==[9,1]
    assert result.state==final_calls[0][0].state
    assert x.base==ProjectState()


def test_actual_gpt_first_repair_is_saved_as_unverified_initial_draft(case):
    from extraction.structured_initial import ingest_initial
    x=case;events=[]
    class InitialGPT(RecordedGPT):
        def structured_extract(self,payload):
            self.calls.append('extract_'+payload['extraction_part'])
            return StructuredDraft.model_validate({'fields':[f for f in x.f['initial']['fields'] if f['path'] in payload['fields']]})
    model=InitialGPT(x);budget=RecoveryBudget(1)
    result=ingest_initial(SimpleNamespace(model=model,template=x.t,fields=x.t.fields),x.base,x.text,
        '01-equipment-reservation.txt',trace=lambda e,d:events.append((e,d)),budget=budget)
    assert not result.source_review_verified and result.review_blocked and result.state.assessment_pending
    assert x.source.digest not in result.state.documents and budget.remaining==0
    assert x.t.export(result.state)==x.t.export(x.after.state)
    assert next(d['draft'] for e,d in events if e=='structured_initial_extracted')==x.f['initial']
    assert any(e=='structured_initial_semantic_unresolved' for e,d in events)
    assert not any(e=='structured_initial_accepted' for e,d in events)


@pytest.mark.parametrize('binding_status',['default','supported','insufficient','uncertain'])
def test_recorded_claude_form_opt_initial_analysis_preserves_exact_output(case,binding_status):
    """Recorded FORM_OPT responses; default path needs no synthetic response."""
    from extraction.structured_initial import ingest_initial
    x=case;f=json.loads((ROOT/'tests/fixtures/claude_form_opt_v7_replay.json').read_text(encoding='utf8'))
    assert sha256(x.text.encode()).hexdigest()==f['source_sha256']
    class RecordedClaude(ClaudeExtractor):
        supports_completion_binding_audit = ClaudeExtractor.supports_completion_binding_audit if binding_status == "default" else True
        def __init__(self):
            self.calls=[];self.reviews=deepcopy(f['reviews']);self.patches=deepcopy(f['patches']);self.completion=deepcopy(f['completion'])
        def structured_extract(self,payload):
            self.calls.append('extract_'+payload['extraction_part'])
            return StructuredDraft.model_validate({'fields':[row for row in f['initial']['fields'] if row['path'] in payload['fields']]})
        def structured_review(self,payload):
            phase=payload['review_phase'];self.calls.append(phase)
            return REVIEW_SCHEMAS[phase].model_validate(self.reviews[phase].pop(0))
        def structured_correct(self,payload):
            self.calls.append('correct');return StructuredPatch.model_validate(self.patches.pop(0))
        def completion_inventory(self,payload):
            self.calls.append('inventory');groups={}
            facts=[fact for fact in f['completion'][0]['facts'] if fact['fact_id'].startswith('S')]
            for fact in facts:
                groups.setdefault(fact['source_ref'],[]).append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
            inv=CompletionInventory(segments=[{'source_ref':ref,'facts':rows} for ref,rows in sorted(groups.items())])
            assert condition_records(inv)==facts
            return inv
        def review_completion_coverage(self,payload):
            self.calls.append('completion');return CompletionCoverageReview.model_validate(self.completion.pop(0)['review'])
        def review_completion_bindings(self,payload):
            from extraction.completion_evidence import CompletionBindingReview
            self.calls.append('binding_semantics')
            ids=[row['binding_id'] for row in payload['bindings']]
            assert ids
            if binding_status=='supported':
                return CompletionBindingReview(supported_ids=ids,problems=[])
            return CompletionBindingReview(supported_ids=ids[1:],problems=[{'binding_id':ids[0],
                'status':binding_status,'reason':'모의 독립 검토 근거 불일치'}])
    m=RecordedClaude();budget=RecoveryBudget(5);events=[]
    result=ingest_initial(SimpleNamespace(model=m,template=x.t,fields=x.t.fields),ProjectState(),x.text,
        '01-equipment-reservation.txt',trace=lambda e,d:events.append((e,d)),budget=budget)
    # The default path uses only the historical 16 replies. Explicit opt-in
    # separately retains the optional checker tests with a synthetic reply.
    assert budget.remaining==3
    if binding_status == 'default':
        assert len(m.calls)==16 and 'binding_semantics' not in m.calls
    else:
        assert len(m.calls)==17 and m.calls[-1]=='binding_semantics'
    assert not m.patches and not m.completion and not any(m.reviews.values())
    assert next(d['draft'] for e,d in events if e=='structured_initial_extracted')==f['initial']
    repairs=[d for e,d in events if e=='structured_initial_semantic_patch']
    if binding_status in ('default','supported'):
        assert result.source_review_verified and not result.review_blocked and not result.reviews
        assert [d['changes'] for d in repairs]==f['expected_changes']
        assert [d['remaining_issues'] for d in repairs]==f['expected_remaining']
        assert x.t.export(result.state)==f['expected']
    else:
        assert not result.source_review_verified and result.review_blocked and result.reviews
        assert [d['changes'] for d in repairs]==f['expected_changes'][:1]
        assert x.t.export(result.state)!=f['expected']
        assert any(e=='completion_binding_review_disputed' for e,d in events)
        assert not any(e=='structured_initial_accepted' for e,d in events)


@pytest.fixture(scope='module')
def final03_progress():
    """Replay FINAL03 from the independently reconciled completion receipt onward."""
    from extraction.semantic_validator import validate_semantic_correction
    f = json.loads((ROOT/'tests/fixtures/gpt_final03_progress_replay.json').read_text(encoding='utf8'))
    text = f['source']; assert sha256(text.encode()).hexdigest() == f['source_sha256']
    source, t, base, segments = Source(text), Template(ROOT/'templates/planning-template.json'), ProjectState(), review_segments(text)
    candidate, report = inspect_candidate(t, base, StructuredDraft.model_validate(f['initial']), source, 0, len(text))
    assert not report.issues
    draft = report.normalized
    groups = {}
    for fact in f['completion']['facts']:
        groups.setdefault(fact['source_ref'], []).append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inventory = CompletionInventory(segments=[{'source_ref':ref,'facts':fs} for ref,fs in sorted(groups.items())])
    assert condition_records(inventory) == f['completion']['facts']

    class RecordedFinal03:
        supports_completion_coverage = supports_scoped_semantic_review = supports_field_semantic_audit = True
        def __init__(self): self.calls = []
        def completion_inventory(self, p):
            self.calls.append('inventory'); return inventory.model_copy(deep=True)
        def review_completion_coverage(self, p):
            self.calls.append('completion'); return CompletionCoverageReview.model_validate(f['completion']['review'])
        def structured_review(self, p):
            assert p['review_phase'] == 'recheck'
            self.calls.append('recheck'); return RecheckVerdict.model_validate(f['recheck'])

    model = RecordedFinal03()
    r = SemanticReviewer(model,t,t.fields,text,0,payload(),RecoveryBudget(2),None)
    prior = r.audit_completion(StructuredVerdict.model_validate(f['prior_base']),candidate,draft)
    assert prior.model_dump(mode='json') == f['prior'] and len(prior.issues) == 43
    plan = build_correction_plan(prior,t,len(segments),draft,candidate.state,scoped=True)
    result = validate_semantic_correction(StructuredPatch.model_validate(f['received_patch']), template=t,base=base,
        draft=draft,previous_state=candidate.state,verdict=prior,plan=plan,source=source,start=0,end=len(text),
        segments=segments,scoped=True,field_audit_required=True,revision=1,trace=None)
    assert not result.errors
    after, new = result.candidate, result.draft
    changes = actual_changes(draft,new)
    assert changes == f['changes'] and len(changes) == 13
    checked = r.recheck(after,new,changes,prior.issues,previous_draft=draft,previous_state=candidate.state)
    assert checked.model_dump(mode='json') == f['merged']
    assert model.calls == ['inventory','completion','recheck']
    return SimpleNamespace(f=f,text=text,source=source,t=t,base=base,segments=segments,candidate=candidate,draft=draft,
                           prior=prior,plan=plan,after=after,new=new,changes=changes,checked=checked,model_type=RecordedFinal03)


def test_final03_actual_mixed_repair_keeps_all_independently_checked_progress(final03_progress):
    x = final03_progress
    # Remove only the new internal receipt to exercise the former exact guard.
    legacy = x.checked.model_copy(deep=True); legacy._completion_progress_proof = None
    bad = new_change_errors(x.prior,legacy,x.changes,x.t,x.draft,x.new,segments=x.segments,strict=True)
    assert len(bad) == 2
    rejected = DraftInspection(x.new,[],[])
    for issue, targets in bad:
        rejected.add('semantic_change_regression:'+issue.description,sorted(targets,key=repr))
    partial = salvage_semantic_patch(x.t,x.base,x.draft,StructuredPatch.model_validate(x.f['patch']),
        x.plan.allowed,x.prior,x.source,0,len(x.text),rejected)
    assert partial[-1] == {(t['path'],t['local_key']) for t in x.f['deferred']}
    assert len(actual_changes(x.draft,partial[2].normalized)) == 8
    # Do not erase either certified gap, either repeated finding, or any original criteria.
    assert not new_change_errors(x.prior,x.checked,x.changes,x.t,x.draft,x.new,segments=x.segments,strict=True)
    assert not x.checked.valid and len(x.checked.issues) == 4
    assert len({i.source_indices[0] for i in x.checked.issues}) == 2
    assert sum(i._completion_gap for i in x.checked.issues) == 2
    assert '_completion_progress_proof' not in x.checked.model_dump()
    with pytest.raises(ValueError):
        StructuredVerdict.model_validate(dict(x.checked.model_dump(),_completion_progress_proof=[]))


@pytest.mark.parametrize('fault',['required_value','old_criterion','same_diff_other_context','different_source','no_independent_receipt'])
def test_final03_mixed_progress_cannot_reuse_stale_or_incomplete_evidence(final03_progress,fault):
    x=final03_progress; before=x.draft.model_copy(deep=True); after=x.new.model_copy(deep=True)
    checked=x.checked.model_copy(deep=True); segments=x.segments.copy()
    if fault=='required_value':next(f for f in after.fields if f.path=='data_rules.fields.required' and f.value is True).value=False
    elif fault=='old_criterion':next(f for f in after.fields if f.path==C).value.pop(0)
    elif fault=='same_diff_other_context':
        for d in (before,after):next(f for f in d.fields if f.path=='overview.summary').value='다른 프로젝트 설명'
    elif fault=='different_source':segments.append('다른 원문')
    else:
        proof=checked._completion_progress_proof
        checked._completion_progress_proof=(*proof[:3],frozenset())
    assert new_change_errors(x.prior,checked,actual_changes(before,after),x.t,before,after,segments=segments,strict=True)


def test_final03_coordinator_preserves_progress_without_extra_salvage_review(final03_progress):
    from extraction.semantic_coordinator import review_and_repair
    from core.model_runtime import ModelError
    x=final03_progress; events=[]; budget=RecoveryBudget(2)
    class RepairModel(x.model_type):
        def __init__(self):super().__init__();self.corrections=[]
        def structured_correct(self,p):
            self.corrections.append(p)
            if len(self.corrections)==1:return StructuredPatch.model_validate(x.f['received_patch'])
            # There is no real subsequent correction response. Do not invent success.
            raise ModelError('recording ends before the next repair response',kind='request_rejected')
    model=RepairModel()
    def recorded_review(reviewer,candidate,draft):
        return reviewer.audit_completion(StructuredVerdict.model_validate(x.f['prior_base']),candidate,draft)
    with patch.object(SemanticReviewer,'review',recorded_review):
        result,notes=review_and_repair(SimpleNamespace(model=model,template=x.t,fields=x.t.fields),x.base,x.draft,x.candidate,
            x.source,0,len(x.text),payload(),budget,lambda e,d:events.append((e,d)))
    assert notes and result.state==x.after.state and x.base==ProjectState()
    assert model.calls==['inventory','completion','recheck'] and len(model.corrections)==2
    assert budget.remaining==0
    assert {(t['path'],t['local_key']) for t in model.corrections[1]['repair_targets']} == {
        (i.targets[0].path,i.targets[0].local_key) for i in x.checked.issues if i._completion_gap}
    assert [len(d['changes']) for e,d in events if e=='structured_initial_semantic_patch']==[13]
    assert not any(e=='structured_semantic_regression_partial' for e,d in events)


@pytest.mark.parametrize('mode', ['auto', 'guided'])
def test_final03_accuracy_scope_rejects_real_out_of_range_without_inventing_missing_field(final03_progress, mode):
    from jsonschema import Draft202012Validator
    from providers.gpt.schema_adapter import prepare_contract_schema, prepare_schema
    x = final03_progress
    bad, good = x.f['accuracy_responses']
    fields = [dict(f.model_dump(mode='json'), review_index=n) for n, f in enumerate(x.draft.fields)]
    assert len(fields) == 143 and fields[66]['path'] == 'user_experience.screens.related_features'
    request = {'current_draft':fields, 'review_phase':'accuracy', 'verification_kind':'initial',
               'field_audit_required':True, 'missing_issues':[{'issue_id':c['issue_id']} for c in bad['missing_checks']]}
    snapshot = deepcopy(request)
    original = AccuracyVerdict.model_json_schema()
    old = prepare_schema(original, mode)
    new = prepare_contract_schema(AccuracyVerdict, mode, payload=request)
    assert not list(Draft202012Validator(old.original).iter_errors(bad))
    schema = new.native if mode == 'auto' else new.original
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    assert any(e.validator == 'maximum' for e in validator.iter_errors(bad))
    assert not list(validator.iter_errors(good))
    assert request == snapshot and AccuracyVerdict.model_json_schema() == original
    def audit(raw):
        return field_audit_errors(AccuracyVerdict.model_validate(raw), x.draft, x.t, x.candidate.state)
    assert set(audit(bad)) == {'semantic_field_audit_invalid_or_duplicate_index:143', 'semantic_field_audit_incomplete:66'}
    assert not audit(good)
    # Do not infer supported status for a missing field or silently deduplicate.
    missing = deepcopy(good); missing['field_audit']['supported'].remove(66)
    assert 'semantic_field_audit_incomplete:66' in audit(missing)
    duplicate = deepcopy(good); duplicate['field_audit']['supported'].append(66)
    assert 'semantic_field_audit_invalid_or_duplicate_index:66' in audit(duplicate)
    # Unknown/invalid input inventory must not activate a narrower initial schema.
    invalid = dict(request, current_draft=[{'review_index':1}])
    assert prepare_contract_schema(AccuracyVerdict, mode, payload=invalid) == old
    optional = dict(request, field_audit_required=False)
    assert prepare_contract_schema(AccuracyVerdict, mode, payload=optional) == old
