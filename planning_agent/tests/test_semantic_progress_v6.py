"""Actual v5 GPT rechecks, conservative partial progress, and wire-index safety.
All model responses are recorded or explicitly simulated; no live API or .env.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import pytest

from core.model_runtime import RecoveryBudget, run_model_stage
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, StructuredField,
    StructuredVerdict, RecheckVerdict, SemanticIssue, SemanticTarget, issue_id, hold_issue)
from extraction.structured_candidate import inspect_candidate, apply_patch
from extraction.semantic_reviewer import (SemanticReviewer, merge_recheck, normalize_review_receipts,
    retain_unapplied_resolutions, retain_unproven_completion_findings, retain_disputed_false_positives,
    recheck_change_scope, recheck_errors)
from extraction.semantic_correction import actual_changes
from extraction.semantic_validator import new_change_errors, append_only_completion_changes
from extraction.completion_coverage import (CompletionInventory, CompletionCoverageReview,
    CompletionReceipt, CriterionBinding, condition_records, receipt_errors, features,
    _auditor_receipt_errors, normalize_exact_criterion_indices, request_completion_coverage)
from providers.gpt.adapter import GPTExtractor
from providers.claude.adapter import ClaudeExtractor
from providers.gemini.adapter import GeminiExtractor

ROOT=Path(__file__).resolve().parents[1]
C='release_scope.features.done_criteria'

class RecordedModel:
    supports_completion_coverage=True
    supports_scoped_semantic_review=True
    supports_field_semantic_audit=True
    def __init__(self, inv, receipt):
        self.inv=inv; self.receipt=receipt; self.calls=[]; self.recheck=None
    def completion_inventory(self,p):
        self.calls.append('inventory');return self.inv.model_copy(deep=True)
    def review_completion_coverage(self,p):
        self.calls.append('coverage');return self.receipt.model_copy(deep=True)
    def structured_review(self,p):
        assert p['review_phase']=='recheck'
        self.calls.append('recheck');return self.recheck.model_copy(deep=True)

@pytest.fixture(scope='module')
def replay():
    f=json.loads((ROOT/'tests/fixtures/gpt_semantic_progress_v6_replay.json').read_text(encoding='utf8'))
    text=f['source'];assert sha256(text.encode()).hexdigest()==f['source_sha256']
    seg=review_segments(text);t=Template(ROOT/'templates/planning-template.json');base=ProjectState();source=Source(text)
    candidate, report=inspect_candidate(t,base,StructuredDraft.model_validate(f['initial']),source,0,len(text))
    assert not report.issues;draft=report.normalized
    groups={}
    for fact in f['completion']['facts']:
        groups.setdefault(fact['source_ref'],[]).append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inv=CompletionInventory(segments=[{'source_ref':ref,'facts':fs} for ref,fs in sorted(groups.items())])
    assert condition_records(inv)==f['completion']['facts']
    receipt=CompletionCoverageReview.model_validate(f['completion']['review'])
    assert not receipt_errors(receipt,condition_records(inv),seg,features(t.export(candidate.state)))
    return SimpleNamespace(f=f,text=text,seg=seg,t=t,base=base,source=source,candidate=candidate,draft=draft,inv=inv,receipt=receipt)

def reviewer(x):
    model=RecordedModel(x.inv,x.receipt)
    r=SemanticReviewer(model,x.t,x.t.fields,x.text,0,{'previous_context':'','identities':{}},RecoveryBudget(5),None)
    prior=r.audit_completion(StructuredVerdict.model_validate(x.f['ordinary']),x.candidate,x.draft)
    assert prior.model_dump(mode='json')==x.f['prior']
    assert len(prior.issues)==50 and sum(i._completion_gap for i in prior.issues)==46
    return r,prior

def candidate(x,patch_data,expected, before=None):
    before=x.draft if before is None else before
    result, report=inspect_candidate(x.t,x.base,apply_patch(before,StructuredPatch.model_validate(patch_data)),x.source,0,len(x.text))
    assert not report.issues
    changes=actual_changes(before,report.normalized);assert changes==expected
    return result,report.normalized,changes

def revision(x,n):
    r,prior=reviewer(x);record=x.f['revisions'][n]
    after, draft, changes=candidate(x,record['patch'],record['changes'])
    raw=RecheckVerdict.model_validate(record['recheck'])
    assert {issue_id(i) for i in prior.issues}=={c.issue_id for c in raw.issue_checks}
    r.model.recheck=raw
    checked=r.recheck(after,draft,changes,prior.issues,previous_draft=x.draft,previous_state=x.candidate.state)
    assert checked.model_dump(mode='json')==record['merged']
    assert r.model.calls==['inventory','coverage','recheck']
    return prior,checked,draft,changes,raw

def errors(x,prior,checked,draft,changes=None,strict=True):
    return new_change_errors(prior,checked,actual_changes(x.draft,draft) if changes is None else changes,
        x.t,x.draft,draft,segments=x.seg,strict=strict)

@pytest.mark.parametrize('n',[0,1,2])
def test_actual_recorded_rechecks_keep_progress_and_all_pending_issues(replay,n):
    x=replay;prior,checked,draft,changes,_=revision(x,n)
    assert append_only_completion_changes(changes,x.draft,draft,x.seg)
    assert not errors(x,prior,checked,draft,changes)
    marked=[i for i in checked.issues if i._pending_completion_overlap]
    assert len(marked)==(2 if n<2 else 0)
    assert not checked.valid
    assert {i.description for i in marked}==set(x.f['revisions'][n]['rejected'])
    for i in marked:
        assert i.targets and i._pending_completion_overlap
        assert all(iid in {issue_id(j) for j in checked.issues if j._completion_gap} for iid in i._pending_completion_overlap)
        assert issue_id(i) not in i._pending_completion_overlap
    assert len({issue_id(i) for i in prior.issues}-{issue_id(i) for i in checked.issues})==[47,48,49][n]

@pytest.mark.parametrize('n',[0,1])
def test_actual_coordinator_adopts_only_unverified_progress(replay,n):
    from extraction.semantic_coordinator import review_and_repair
    x=replay; r,prior=reviewer(x);record=x.f['revisions'][n];r.model.recheck=RecheckVerdict.model_validate(record['recheck'])
    r.model.structured_correct=lambda _:StructuredPatch.model_validate(record['raw_patch'])
    proc=SimpleNamespace(model=r.model,template=x.t,fields=x.t.fields); traces=[]
    with patch.object(SemanticReviewer,'review',return_value=prior):
        result,notes=review_and_repair(proc,x.base,x.draft,x.candidate,x.source,0,len(x.text),
            {'previous_context':'','identities':{}},RecoveryBudget(1),lambda e,d:traces.append((e,d)))
    assert notes and result is not x.candidate
    event=next(d for e,d in traces if e=='structured_initial_semantic_patch')
    assert event['changes']==record['changes']
    assert not any(e=='structured_semantic_patch_rejected' for e,_ in traces)
    assert r.model.calls[-1]=='recheck'
    assert x.base==ProjectState()

@pytest.mark.parametrize('fault',['not_certified','not_pending','different_source','expanded_scope','remove','held','unsupported','distorted','regression','relation','uncertain_change','unrelated_evidence','absent_change_check','changed_prior_scope'])
def test_overlap_never_authorizes_other_faults(replay,fault):
    x=replay; prior,checked,draft,changes,raw=revision(x,0)
    prior=prior.model_copy(deep=True);checked=checked.model_copy(deep=True)
    marked=next(i for i in checked.issues if i._pending_completion_overlap);old_id=marked._pending_completion_overlap[0]
    old=next(i for i in prior.issues if issue_id(i)==old_id)
    remaining=next(i for i in checked.issues if issue_id(i)==old_id)
    if fault=='not_certified':old._completion_gap=False
    elif fault=='not_pending':checked.issues.remove(remaining)
    elif fault=='different_source':marked.source_indices=[0]
    elif fault=='expanded_scope':marked.targets.append(SemanticTarget(path=C,local_key='장비 예약 신청',action='upsert'))
    elif fault=='remove':marked.targets[0].action='remove'
    elif fault=='held':marked._held_targets=tuple(marked.targets);marked.targets=[]
    elif fault in ('unsupported','distorted','regression','relation'):marked.kind=fault
    elif fault=='changed_prior_scope':remaining.targets=remaining.targets[:-1]
    else:
        # A valid new issue receipt cannot by itself cover an unsupported change.
        if fault=='uncertain_change':raw.change_checks[0].status='uncertain'
        elif fault=='unrelated_evidence':raw.change_checks[0].source_indices=[0]
        else:raw.change_checks.pop()
        checked=merge_recheck(raw,prior.issues,changes,segments=x.seg)
        assert not any(i._pending_completion_overlap for i in checked.issues)
    assert errors(x,prior,checked,draft,changes)

@pytest.mark.parametrize('fault',['remove_criterion','replace_criterion','reorder','lost_quote','fake_quote','change_mode','metadata_change','remove_field','unrelated_field','empty_addition','quote_only'])
def test_partial_progress_requires_exact_append_only_preservation(replay,fault):
    x=replay;prior,checked,draft,_,_=revision(x,0);draft=draft.model_copy(deep=True)
    target=next(i for i in checked.issues if i._pending_completion_overlap).targets[0]
    f=next(f for f in draft.fields if f.path==target.path and f.local_key==target.local_key)
    old=next(k for k in x.draft.fields if k.path==f.path and k.local_key==f.local_key)
    if fault=='remove_criterion':f.value.pop(0)
    elif fault=='replace_criterion':f.value[0]='다른 결과를 저장한다.'
    elif fault=='reorder':f.value[0],f.value[1]=f.value[1],f.value[0]
    elif fault=='lost_quote':f.quotes.remove(old.quotes[0])
    elif fault=='fake_quote':f.quotes.append('원문에 절대 없는 검증용 인용입니다')
    elif fault=='change_mode':f.mode='append'
    elif fault=='metadata_change':f.feature_keys=['FEAT-001']
    elif fault=='remove_field':draft.fields.remove(f)
    elif fault=='unrelated_field':next(k for k in draft.fields if k.path=='overview.summary').value='변경'
    elif fault=='empty_addition':f.value.append(' ')
    elif fault=='quote_only':f.value=old.value.copy()
    assert not append_only_completion_changes(actual_changes(x.draft,draft),x.draft,draft,x.seg)
    assert errors(x,prior,checked,draft)

def test_private_provenance_cannot_be_supplied_by_model():
    original={'kind':'classification','description':'근거','source_indices':[0],'targets':[]}
    for key,value in [('_completion_gap',True),('_pending_completion_overlap',['id'])]:
        with pytest.raises(ValueError):SemanticIssue.model_validate(dict(original,**{key:value}))
    assert not SemanticIssue.model_validate(original)._completion_gap
    assert set(SemanticIssue.model_json_schema()['properties'])==set(original)

def final_receipt(x):
    rec=x.f['revisions'][2];_,before,_=candidate(x,rec['patch'],rec['changes'])
    after,draft,changes=candidate(x,x.f['fourth_patch'],x.f['fourth_changes'],before)
    doc=x.t.export(after.state);rows=features(doc)
    p={'source_text':x.text,'source_segments':[{'index':i,'text':s} for i,s in enumerate(x.seg)],
       'source_conditions':condition_records(x.inv),'candidate_requirements':doc,
       'active_features':[{'id':k,'name':v['name'],'included_in_release':v['included_in_release']} for k,v in rows.items()],
       'before_features':[]}
    return p,CompletionCoverageReview.model_validate(x.f['final_receipt'])

def test_real_final_receipt_exact_five_indices_fixed_four_wrong_quotes_still_rejected(replay):
    x=replay;p,raw=final_receipt(x);act=features(p['candidate_requirements']);facts=p['source_conditions']
    assert _auditor_receipt_errors(raw,facts,x.seg,act)==x.f['final_errors']
    snapshot=raw.model_dump(mode='json');events=[]
    fixed=normalize_exact_criterion_indices(raw,p,trace=lambda e,d:events.append((e,d)))
    assert raw.model_dump(mode='json')==snapshot
    assert len(events)==1 and len(events[0][1]['bindings'])==5
    assert {b['fact_id'] for b in events[0][1]['bindings']}=={'S94-F0','S95-F0','S147-F0','S165-F0','S167-F0'}
    e=_auditor_receipt_errors(fixed,facts,x.seg,act)
    assert e.count('completion_coverage_invalid_criterion_binding')==4
    assert e[-1]=='completion_coverage_invalid_fact_scope:S120-F0,S121-F0,S122-F0,S123-F0'
    assert normalize_exact_criterion_indices(fixed,p) is fixed
    assert [c.fact_id for c in fixed.checks]==[c.fact_id for c in raw.checks]
    for a,b in zip(raw.checks,fixed.checks):
        assert a.model_dump(exclude={'bindings'})==b.model_dump(exclude={'bindings'})
        for x,y in zip(a.bindings,b.bindings):assert x.feature_id==y.feature_id and x.criterion_quote==y.criterion_quote

def test_real_final_remaining_four_require_independent_scoped_retry(replay):
    x=replay;p,raw=final_receipt(x);active=features(p['candidate_requirements']);facts=p['source_conditions']
    fixed=normalize_exact_criterion_indices(raw,p)
    from extraction.completion_coverage import _completion_retry_scope
    pending={'S120-F0','S121-F0','S122-F0','S123-F0'}
    feedback={'kind':'candidate_validation','stage':'completion_coverage','previous_response':fixed.model_dump(mode='json'),
              'issues':_auditor_receipt_errors(fixed,facts,x.seg,active)}
    wire,preserved,_,_=_completion_retry_scope(dict(p,recovery_feedback=feedback))
    assert set(wire['retry_fact_ids'])==pending and len(preserved)==len(fixed.checks)-4
    # This is a mock *new* response for the four failed receipts, not recorded GPT success.
    def respond(wire,*args,**kwargs):
        assert set(wire['retry_fact_ids'])==pending
        result=CompletionCoverageReview(checks=[c.model_copy(deep=True) for c in fixed.checks if c.fact_id in pending])
        for c in result.checks:
            for b in c.bindings:b.criterion_quote=active[b.feature_id]['done_criteria'][b.criterion_index]
        return result
    result=request_completion_coverage(respond,dict(p,recovery_feedback=feedback),normalize_indices=True)
    assert not receipt_errors(result,facts,x.seg,active)
    assert {c.fact_id:c for c in result.checks if c.fact_id not in pending}=={c.fact_id:c for c in preserved}

def small_case():
    text='직원이 제출하고 결과를 표시한다.'
    p={'source_text':text,'source_segments':[{'index':0,'text':text}],
       'active_features':[{'id':'FEAT-001','name':'제출','included_in_release':True}], 'before_features':[],
       'candidate_requirements':{'release_scope':{'features':[{'id':'FEAT-001','name':'제출','done_criteria':[text,'기존 기록을 유지한다.']}]}}}
    f={'fact_id':'S0-F0','source_ref':0,'claim':text,'disposition':'required','feature_ids':['FEAT-001'],'quotes':[text],'reason':'명시 조건'}
    p['source_conditions']=[f]
    r=CompletionCoverageReview(checks=[CompletionReceipt(fact_id='S0-F0',decision='covered',bindings=[CriterionBinding(feature_id='FEAT-001',criterion_index=1,criterion_quote=text)],missing_feature_ids=[],source_quotes=[text],reason='원문 근거')])
    return p,r

@pytest.mark.parametrize('adapter,expected',[(GPTExtractor,0),(ClaudeExtractor,1),(GeminiExtractor,1)])
def test_gpt_wire_resolves_criterion_reference_and_other_adapters_keep_full_receipts(adapter,expected):
    p,r=small_case();model=adapter.__new__(adapter)
    wire = r
    if adapter is GPTExtractor:
        from providers.gpt.completion_transport import CompletionReferenceReview
        data = r.model_dump(mode='json')
        for check in data['checks']:
            del check['source_quotes']
            for binding in check['bindings']:
                del binding['criterion_quote']
                binding['criterion_index'] = 0
        wire = CompletionReferenceReview.model_validate(data)
    with patch.object(model,'request',return_value=wire) as call:
        result=model.review_completion_coverage(p)
        assert call.call_count==1 and result.checks[0].bindings[0].criterion_index==expected
    assert r.checks[0].bindings[0].criterion_index==1
    assert bool(receipt_errors(result,p['source_conditions'],review_segments(p['source_text']),features(p['candidate_requirements'])))==(expected==1)

@pytest.mark.parametrize('fault',['duplicate_quote','fake_quote','partial_quote','wrong_feature','inactive','negative','far_index','valid_index','empty_quote','wrong_source','duplicate_binding','wrong_scope'])
def test_exact_index_fix_does_not_waive_other_guards(fault):
    p,r=small_case();b=r.checks[0].bindings[0];row=p['candidate_requirements']['release_scope']['features'][0]
    if fault=='duplicate_quote':row['done_criteria'].append(b.criterion_quote)
    elif fault=='fake_quote':b.criterion_quote='원문에 없는 조건'
    elif fault=='partial_quote':b.criterion_quote=b.criterion_quote[:7]
    elif fault=='wrong_feature':b.feature_id='FEAT-999'
    elif fault=='inactive':p['active_features']=[]
    elif fault=='negative':b.criterion_index=-1
    elif fault=='far_index':b.criterion_index=99
    elif fault=='valid_index':b.criterion_index=0
    elif fault=='empty_quote':b.criterion_quote=''
    elif fault=='wrong_source':r.checks[0].source_quotes=['없는 원문']
    elif fault=='duplicate_binding':r.checks[0].bindings.append(b.model_copy())
    elif fault=='wrong_scope':p['source_conditions'][0]['feature_ids']=['FEAT-002']
    act=features(p['candidate_requirements']);result=normalize_exact_criterion_indices(r,p)
    if fault in ('wrong_source','duplicate_binding','wrong_scope'):assert receipt_errors(result,p['source_conditions'],review_segments(p['source_text']),act)
    else:assert result is r
