"""Real recorded initial/failed recheck; explicitly simulated independent and final replies.

No API or credentials are used. Tests exercise production coordinator, validator,
scoped classification, and final review, not a replacement successful GPT run.
"""
from copy import deepcopy
from collections import defaultdict
from types import SimpleNamespace
import pytest
from core.model_runtime import ModelError, RecoveryBudget
from core.planning_schema import ProjectState, IDENTITIES
from extraction.completion_coverage import (CompletionInventory,
    CompletionCoverageReview, CriterionBinding, SupplementalCondition, condition_records, features)
from extraction.semantic_reviewer import SemanticReviewer, completion_recheck_disputes, REVIEW_SCHEMAS
from extraction.structured_contracts import StructuredDraft, StructuredPatch, RecheckVerdict
from extraction.structured_initial import ingest_initial
from tests.test_semantic_ownership_candidate import recorded


# Exact criterion positions in the recorded first repair. Test-only simulated
# semantic receipts, not a claim of a successful live model judgment.
M = {23:[0,3,5],37:[2],44:[2],75:[2],76:[2],81:[1,2],87:[1,3],95:[4],96:[5],
     97:[2],98:[2],101:[6],102:[6],103:[6],105:[7],106:[7],107:[7],108:[7],
     111:[5],112:[5],113:[5],115:[4],116:[4],117:[4],118:[4],121:[5],122:[5],123:[5],
     125:[8],129:[3],135:[3],141:[3],147:[9],149:[9],154:[10],155:[10],159:[6],
     164:[8],165:[9],166:[8]}
OVERRIDE = {('S95-F3','FEAT-003'):[4],('S95-F3','FEAT-004'):[4],
    **{(f'S{i}-F0',fid):[3] for i in (97,98) for fid in ('FEAT-003','FEAT-004')},
    ('S125-F0','FEAT-003'):[6],
    **{(f'S{i}-F0',fid):[idx] for i in (147,165) for fid,idx in [('FEAT-002',3),('FEAT-005',4)]},
    **{(f'S{i}-F0',fid):[idx] for i in (154,155) for fid,idx in [('FEAT-002',4),('FEAT-003',7),('FEAT-004',7),('FEAT-005',5)]}}


class Replay:
    supports_partitioned_initial = True
    supports_completion_coverage = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True

    def __init__(self, f, mode='same'):
        self.f, self.mode, self.calls = f, mode, []
        groups = defaultdict(list)
        for fact in f['completion']['facts']:
            if fact['fact_id'].startswith('S'):
                groups[fact['source_ref']].append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
        self.inv = CompletionInventory(segments=[{'source_ref':i,'facts':fs} for i,fs in sorted(groups.items())])
        self.receipt = CompletionCoverageReview.model_validate(f['completion']['review'])
        self.rechecks = 0

    def structured_extract(self,p):
        self.calls.append(('extract',deepcopy(p)))
        return StructuredDraft.model_validate({'fields':[f for f in self.f['initial']['fields'] if f['path'] in p['fields']]})

    def structured_correct(self,p):
        self.calls.append(('patch',deepcopy(p)))
        return StructuredPatch.model_validate(self.f['first_patch'])

    def structured_review(self,p):
        phase=p['review_phase']; self.calls.append((phase,deepcopy(p)))
        if phase=='recheck':
            self.rechecks+=1
            raw=deepcopy(self.f['recheck'])
            if self.rechecks==1 or self.mode=='repeat':
                return RecheckVerdict.model_validate(raw)
            assert self.rechecks==2 and len(p['completion_reconciliation'])==2
            raw['valid']=True; raw['issues']=[]
            for c in raw['issue_checks']:
                if c['status']=='false_positive':
                    c.update(status='resolved',locations=[],reason='모의 재검토: 원문과 실제 추가 기준 확인')
            for c in raw['change_checks']:
                if c['status']=='unsupported':
                    c.update(status='supported',reason='모의 재검토: 독립 분류와 실제 변경을 대조')
            return RecheckVerdict.model_validate(raw)
        if phase=='accuracy' and p.get('verification_kind')=='final':
            return REVIEW_SCHEMAS[phase].model_validate({'valid':True,'issues':[],'missing_checks':[],
                'field_audit':{'supported':list(range(len(p['current_draft']))),'problems':[],'uncertain':[]}})
        return REVIEW_SCHEMAS[phase].model_validate(self.f[phase])

    def completion_inventory(self,p):
        self.calls.append(('scoped_inventory' if 'classification_scope' in p else 'inventory',deepcopy(p)))
        if 'classification_scope' not in p:
            return self.inv.model_copy(deep=True)
        rows=deepcopy(p['classification_scope'])
        for row in rows:
            for i,fact in enumerate(row['facts']):
                fid=f"S{row['source_ref']}-F{i}"
                if fid in p['disputed_fact_ids']:
                    fact['reason']='모의 독립 원문 재분류'
                    if self.mode=='revise' and fid=='S165-F0':
                        fact['feature_ids']=['FEAT-001']
                    if self.mode=='revise' and fid=='S166-F0':
                        fact['disposition']='other'
                    if self.mode=='bad_inventory':
                        fact['claim']+=' 원문에 없는 추가'
        return CompletionInventory(segments=rows)

    def review_completion_coverage(self,p):
        scoped=p.get('classification_scope_review',False)
        self.calls.append(('scoped_coverage' if scoped else 'completion',deepcopy(p)))
        if not p.get('classification_recheck'):
            return self.receipt.model_copy(deep=True)
        by_id={f['fact_id']:f for f in p['source_conditions']}
        doc=features(p['candidate_requirements'])
        rows=[]
        for raw in self.receipt.checks:
            if raw.fact_id not in by_id:continue
            c=raw.model_copy(deep=True); f=by_id[c.fact_id]
            if f['disposition']=='other':
                c.decision='not_required';c.bindings=[];c.missing_feature_ids=[]
            elif f['disposition']=='required' and (c.decision=='missing' or scoped):
                c.decision='covered';c.bindings=[];c.missing_feature_ids=[]
                for fid in f['feature_ids']:
                    indices=OVERRIDE.get((c.fact_id,fid),M[f['source_ref']])
                    for i in indices:
                        c.bindings.append(CriterionBinding(feature_id=fid,criterion_index=i,criterion_quote=doc[fid]['done_criteria'][i]))
            c.reason='모의 검토: 현재 후보의 정확한 기준을 인용'
            if self.mode=='bad_binding' and scoped and c.bindings:
                c.bindings[0].criterion_quote+=' 원문에 없는 값'
            rows.append(c)
        extra=[]
        if not scoped:
            # Keep the independently discovered E0 condition from the recorded
            # audit in the final review, with a current-candidate binding.
            saved=self.receipt.additional_conditions[0].model_copy(deep=True)
            saved.check.decision='covered'; saved.check.missing_feature_ids=[]
            saved.check.bindings=[CriterionBinding(feature_id='FEAT-001',criterion_index=11,
                criterion_quote=doc['FEAT-001']['done_criteria'][11])]
            extra.append(saved)
            if self.mode=='new_missing':
                # A real source condition not present in the candidate's done
                # criteria: the screen transition, previously classified other.
                fact=by_id['S78-F0']
                assert not any('예약 내역 화면' in x for x in doc['FEAT-001']['done_criteria'])
                extra.append(SupplementalCondition(source_ref=fact['source_ref'],
                    condition={'claim':fact['claim'],'disposition':'required','feature_ids':['FEAT-001'],
                               'quotes':fact['quotes'],'reason':'모의 독립 검토: 신청 완료 후 화면 전환'},
                    check={'fact_id':'E1','decision':'missing','bindings':[],'missing_feature_ids':['FEAT-001'],
                           'source_quotes':fact['quotes'],'reason':'현재 신청 완료 기준에 화면 전환 조건 없음'}))
        return CompletionCoverageReview(checks=rows,additional_conditions=extra)


def setup(recorded, mode='same', budget=3):
    f,source,t,before,draft,after,new,changes,*_=recorded
    m=Replay(f,mode)
    b=RecoveryBudget(budget)
    r=SemanticReviewer(m,t,t.fields,source.text,0,{'previous_context':'','identities':IDENTITIES},b,None)
    prior=r.review(before,draft)
    disputes=completion_recheck_disputes(RecheckVerdict.model_validate(f['recheck']),prior.issues,changes,source.text,t,new,after.state,previous_draft=draft,previous_state=before.state)
    assert len(disputes)==2
    return m,b,r,prior,disputes


@pytest.mark.parametrize('mode',['same','revise'])
def test_scoped_reconciliation_preserves_source_identity_and_candidate_specific_bindings(recorded,mode):
    f,source,t,before,draft,after,new,changes,*_=recorded
    m,b,r,prior,disputes=setup(recorded,mode)
    original=deepcopy(r.completion_auditor.inventories)
    original_reviews=deepcopy(r.completion_auditor.reviews)
    original_doc=t.export(before.state)
    result=r._reconcile_completion_disputes(disputes,after,before.state)
    assert b.remaining==0
    assert len(result)==2
    scope_inventory,scope_coverage=m.calls[-2:]
    assert scope_inventory[0]=='scoped_inventory' and scope_coverage[0]=='scoped_coverage'
    assert scope_inventory[1]['disputed_fact_ids']==['S165-F0','S166-F0']
    assert [s['index'] for s in scope_inventory[1]['source_segments']]==[165,166]
    assert {f['fact_id'] for f in scope_coverage[1]['source_conditions']}=={'S165-F0','S166-F0'}
    assert len(scope_coverage[1]['source_conditions']) < len(f['completion']['facts'])
    assert set(scope_coverage[1]['candidate_requirements'])=={'release_scope'}
    assert scope_coverage[1]['source_text']==source.text
    assert r.completion_auditor.reviews==original_reviews  # no partial full receipt
    assert t.export(before.state)==original_doc
    inv=next(iter(r.completion_auditor.inventories.values()))
    assert [x for x in condition_records(inv) if x['fact_id'] not in ('S165-F0','S166-F0')]==[x for x in condition_records(next(iter(original.values()))) if x['fact_id'] not in ('S165-F0','S166-F0')]
    if mode=='same':
        assert all(x['receipt']['decision']=='covered' for x in result.values())
        assert all(x['receipt']['bindings'] for x in result.values())
    else:
        assert result['SI-d0715adba90fcda9']['fact']['feature_ids']==['FEAT-001']
        assert result['SI-3370f96385af97e0']['receipt']['decision']=='not_required'
        r._completion_revisions.update(result)
        narrowed=r.reconcile_prior_classification(prior,before,draft)
        assert len(narrowed.issues)==len(prior.issues)-1
        x=next(i for i in narrowed.issues if i._completion_fact and i._completion_fact['fact']['fact_id']=='S165-F0')
        assert len(x.targets)==1 and x._completion_fact['receipt']['missing_feature_ids']==['FEAT-001']


@pytest.mark.parametrize('mode,budget,expected_calls,code',[
    ('same',2,[], 'completion_recheck_disagreement'),
    ('bad_inventory',3,['scoped_inventory'],'completion_classification_fact_identity_changed'),
    ('bad_binding',3,['scoped_inventory','scoped_coverage'],'completion_coverage_invalid_criterion_binding'),
])
def test_scoped_failure_is_atomic_and_cannot_skip_budget_or_evidence(recorded,mode,budget,expected_calls,code):
    f,source,t,before,draft,after,new,changes,*_=recorded
    m,b,r,prior,disputes=setup(recorded,mode,budget)
    inv=deepcopy(r.completion_auditor.inventories); reviews=deepcopy(r.completion_auditor.reviews)
    count=len(m.calls)
    with pytest.raises(ModelError) as err:
        r._reconcile_completion_disputes(disputes,after,before.state)
    assert code in err.value.issues
    assert [n for n,p in m.calls[count:]]==expected_calls
    assert r.completion_auditor.inventories==inv and r.completion_auditor.reviews==reviews
    assert not r.completion_auditor.classification_revisions
    assert not r._completion_revisions


@pytest.mark.parametrize('mode,verified', [('same',True),('new_missing',False),('repeat',False)])
def test_recorded_failure_through_actual_ingest_and_final_review(recorded,mode,verified):
    f,source,t,before,draft,after,new,changes,*_=recorded
    m=Replay(f,mode); b=RecoveryBudget(4); events=[]
    out=ingest_initial(SimpleNamespace(model=m,template=t,fields=t.fields),ProjectState(),source.text,
        '01-equipment-reservation.txt',trace=lambda e,d:events.append((e,d)),budget=b)
    assert out.source_review_verified==verified and out.review_blocked!=verified, (out.reviews,b.remaining)
    names=[n for n,p in m.calls]
    assert names.count('inventory')==1 and names.count('scoped_inventory')==1 and names.count('scoped_coverage')==1
    assert names.count('patch')==1 and names.count('recheck')==2 and b.remaining==0
    assert all(len(p['source_conditions'])==2 for n,p in m.calls if n=='scoped_coverage')
    if mode=='repeat':
        assert names[-1]=='recheck' and names.count('completion')==1
        assert t.export(out.state)==t.export(before.state)
    else:
        assert names[-3:]==['coverage','accuracy','completion']
        assert {x['fact_id'] for x in m.calls[-1][1]['source_conditions']}=={x['fact_id'] for x in f['completion']['facts'] if x['fact_id'].startswith('S')}
        if mode=='new_missing':
            verdict=next(d['response'] for e,d in events if e=='structured_semantic_recheck_result')
            assert not verdict['valid'] and any('예약 신청 다음 화면은 예약 내역 화면이다.' in i['description'] for i in verdict['issues'])
            assert any(e=='structured_semantic_patch_rejected' for e,d in events)
            assert t.export(out.state)==t.export(before.state)
        else:
            assert t.export(out.state)==t.export(after.state)
    if verified:
        assert not out.reviews
        assert sum(len(f['done_criteria']) for f in t.export(out.state)['release_scope']['features'])==40
