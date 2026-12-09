"""V5: GPT wire contract and independently verified scope recovery, without paid API."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, StrictStr

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import review_segments
from extraction.completion_coverage import (
    CompletionAuditor, CompletionCoverageReview, CompletionInventory, CompletionReceipt,
    CriterionBinding, SourceCondition, SourceConditionSegment, condition_records, features,
    inventory_errors, receipt_errors, _scoped_inventory_errors,
    _auditor_receipt_errors, _completion_retry_scope,
)
from providers.gpt.schema_adapter import prepare_contract_schema, prepare_schema
from providers.gpt.runtime import GPTSettings, GPTRuntime
from tests.test_gpt_runtime import Client, request, response
from tests.test_gpt_recovery import api_error
from tests.test_gpt_schema import assert_native_constraints
from tests.test_completion_classification_conflict import (
    TEXT, DOC, WireAdapter, make_inventory, make_receipt,
)

ROOT = Path(__file__).parent


def review_for(facts, doc=DOC, decision='covered'):
    return CompletionCoverageReview(checks=[make_receipt(f, decision if f['disposition']=='required' else 'not_required', doc) for f in facts])


def mapping_case(disposition='other', prior_ids=(), decision='covered'):
    inv = make_inventory(dispositions=(disposition, 'required'))
    inv.segments[0].facts[0].feature_ids = list(prior_ids)
    facts = condition_records(inv)
    claimed = dict(facts[0], disposition='required', feature_ids=['FEAT-001'])
    result = CompletionCoverageReview(checks=[make_receipt(claimed, decision), make_receipt(facts[1], 'covered')])
    return inv, facts, result


@pytest.mark.parametrize('disposition,prior_ids', [('other',()), ('other',('FEAT-002',)), ('required',('FEAT-002',))])
@pytest.mark.parametrize('decision', ['covered','missing'])
def test_confirmed_mapping_reuses_independently_reviewed_receipt(disposition, prior_ids, decision):
    inv, facts, result = mapping_case(disposition, prior_ids, decision)
    assert receipt_errors(result, facts, review_segments(TEXT), features(DOC))
    assert not _auditor_receipt_errors(result, facts, review_segments(TEXT), features(DOC))
    original = deepcopy(DOC)
    traces=[]
    def independently_map(p):
        assert p['mapping_disputed_fact_ids'] == ['S0-F0']
        assert 'candidate_requirements' not in p and 'done_criteria' not in str(p)
        rows=deepcopy(p['classification_scope'])
        rows[0]['facts'][0].update(disposition='required',feature_ids=['FEAT-001'],reason='원문에서 제출 동작 확인')
        return CompletionInventory(segments=rows)
    # The original provisional receipt already reviewed exactly FEAT-001 on
    # this candidate. The independent inventory confirms that scope.
    model=WireAdapter(inv,result,reclassify=independently_map)
    budget=RecoveryBudget(5)
    auditor=CompletionAuditor(model,budget=budget,trace=lambda k,v:traces.append((k,deepcopy(v))))
    problems=auditor.audit(TEXT,DOC)
    assert DOC==original and len(model.requests)==3 and budget.remaining==4
    assert [p['decision'] for p in problems]==(['missing'] if decision=='missing' else [])
    verified=next(v for k,v in traces if k=='completion_coverage_verified')
    final=CompletionCoverageReview.model_validate(verified['review'])
    assert not receipt_errors(final,verified['facts'],review_segments(TEXT),features(DOC))
    assert final.checks[1]==result.checks[1]
    assert auditor.audit(TEXT,DOC)==problems and len(model.requests)==3


@pytest.mark.parametrize('fault', ['unknown','duplicate_missing','wrong_index','fake_quote','bad_source','no_reason','duplicate_binding','covered_missing','empty_missing','withdrawn','undecided','subset','inactive_prior'])
def test_provisional_mapping_does_not_bypass_structural_or_scope_guards(fault):
    inv,facts,r=mapping_case('other',(), 'covered')
    c=r.checks[0]; f=facts[0]
    if fault=='unknown': c.bindings[0].feature_id='FEAT-999'
    elif fault=='duplicate_missing': c.decision='missing';c.missing_feature_ids=['FEAT-001','FEAT-001']
    elif fault=='wrong_index': c.bindings[0].criterion_index=99
    elif fault=='fake_quote': c.bindings[0].criterion_quote='원문에 없는 기준'
    elif fault=='bad_source': c.source_quotes=['원문에 없는 구절']
    elif fault=='no_reason': c.reason=' '
    elif fault=='duplicate_binding': c.bindings.append(c.bindings[0].model_copy())
    elif fault=='covered_missing': c.missing_feature_ids=['FEAT-001']
    elif fault=='empty_missing': c.decision='missing';c.missing_feature_ids=[]
    elif fault in ('withdrawn','undecided'): f['disposition']=fault
    elif fault=='subset': f['disposition']='required';f['feature_ids']=['FEAT-001','FEAT-002']
    elif fault=='inactive_prior': f['feature_ids']=['FEAT-999']
    assert receipt_errors(r,facts,review_segments(TEXT),features(DOC),allow_classification_disputes=True,allow_feature_disputes=True)


@pytest.mark.parametrize('fault',['changed_claim','changed_quote','unknown_target','duplicate_target','missing_target','withdrawn','unrelated','wrong_count','wrong_source','inactive_other'])
def test_mapping_inventory_must_preserve_source_identity_and_other_facts(fault):
    inv,_,_=mapping_case()
    segments=review_segments(TEXT); active=features(DOC)
    rows=deepcopy(inv.segments); f=rows[0].facts[0]
    f.disposition='required';f.feature_ids=['FEAT-001']
    refs={0,1};disputed={'S0-F0'}
    old={'FEAT-999':{'id':'FEAT-999','name':'삭제됨'}}
    if fault=='changed_claim':f.claim+=' 새로운 사실'
    elif fault=='changed_quote':f.quotes=['새 원문']
    elif fault=='unknown_target':f.feature_ids=['FEAT-998']
    elif fault=='duplicate_target':f.feature_ids=['FEAT-001','FEAT-001']
    elif fault=='missing_target':f.feature_ids=[]
    elif fault=='withdrawn':f.disposition='withdrawn'
    elif fault=='unrelated':rows[1].facts[0].reason='관계없는 변경'
    elif fault=='wrong_count':rows[0].facts.append(f.model_copy())
    elif fault=='wrong_source':rows[0].source_ref=99
    elif fault=='inactive_other':f.disposition='other';f.feature_ids=['FEAT-999']
    assert _scoped_inventory_errors(CompletionInventory(segments=rows),inv,refs,disputed,segments,active,old,mapping_ids=disputed)


@pytest.mark.parametrize('failure',['budget','wrong_mapping','invalid_fresh','uncertain_fresh'])
def test_no_unverified_mapping_committed(failure):
    inv,_,result=mapping_case()
    def map_it(p):
        rows=deepcopy(p['classification_scope']); rows[0]['facts'][0].update(disposition='required',feature_ids=['FEAT-002'])
        return CompletionInventory(segments=rows)
    def fresh(p):
        if failure=='uncertain_fresh':
            return CompletionCoverageReview(checks=[make_receipt(p['source_conditions'][0],'uncertain')])
        if failure=='invalid_fresh':
            r=review_for(p['source_conditions']);r.checks[0].bindings[0].criterion_quote='잘못된 인용';return r
        return CompletionCoverageReview(checks=[result.checks[0]])
    model=WireAdapter(inv,result,reclassify=map_it,recheck=fresh)
    a=CompletionAuditor(model,budget=RecoveryBudget(1 if failure=='budget' else 2))
    if failure=='uncertain_fresh':
        problems=a.audit(TEXT,DOC);assert len(problems)==1 and problems[0]['decision']=='uncertain'
    else:
        with pytest.raises(ModelError):a.audit(TEXT,DOC)
        assert not a.reviews and next(iter(a.inventories.values()))==inv


def multiple_case():
    text='직원은 요청을 제출한다. 담당자는 처리 결과를 확인한다. 시스템은 결과를 기록한다.'
    segments=review_segments(text)
    inv=CompletionInventory(segments=[SourceConditionSegment(source_ref=n,facts=[SourceCondition(claim=s,disposition='required',feature_ids=['FEAT-001'],quotes=[s],reason='원문 확인')]) for n,s in enumerate(segments)])
    return text,inv


def test_partial_progress_retains_good_receipts_and_retries_only_remaining_scope():
    text,inv=multiple_case(); calls=[]; traces=[]
    def respond(p):
        calls.append(deepcopy(p));r=review_for(p['source_conditions'])
        ids=p.get('retry_fact_ids')
        if ids is not None:r.checks=[c for c in r.checks if c.fact_id in ids]
        if len(calls)==1:
            for c in r.checks[:2]:c.bindings[0].criterion_index=999
        elif len(calls)==2:
            assert ids==['S0-F0','S1-F0'];r.checks[1].bindings[0].criterion_index=999
            r.checks[0].reason='새로 검증된 근거'
        else:
            assert ids==['S1-F0']
        return r
    m=WireAdapter(inv,respond);b=RecoveryBudget(2)
    a=CompletionAuditor(m,budget=b,trace=lambda k,v:traces.append((k,v)))
    assert a.audit(text,DOC)==[] and b.remaining==0 and len(calls)==3
    final=next(v['review'] for k,v in traces if k=='completion_coverage_verified')
    assert next(c for c in final['checks'] if c['fact_id']=='S0-F0')['reason']=='새로 검증된 근거'


def test_partial_schema_failure_does_not_discard_verified_prior_receipts():
    text,inv=multiple_case(); calls=[]
    def respond(p):
        calls.append(deepcopy(p));r=review_for(p['source_conditions']);ids=p.get('retry_fact_ids')
        if ids is not None:r.checks=[c for c in r.checks if c.fact_id in ids]
        if len(calls)==1:r.checks[0].bindings[0].criterion_index=999
        elif len(calls)==2:
            assert ids==['S0-F0'];raise ModelError('invalid wire',kind='response_schema')
        else:assert ids==['S0-F0']
        return r
    b=RecoveryBudget(2);a=CompletionAuditor(WireAdapter(inv,respond),budget=b)
    assert a.audit(text,DOC)==[] and len(calls)==3 and b.remaining==0


def test_native_wire_requires_all_receipt_fields_without_changing_business_schema():
    original=CompletionCoverageReview.model_json_schema();p=prepare_contract_schema(CompletionCoverageReview)
    assert p.native is not None and p.original==prepare_schema(original).original
    assert_native_constraints(p.native)
    assert set(p.native['required'])=={'checks','additional_conditions'}
    receipt=p.native['$defs']['CompletionReceipt']
    assert 'missing_feature_ids' in receipt['required']
    assert receipt['properties']['missing_feature_ids']['type']=='array'
    assert CompletionCoverageReview.model_json_schema()==original
    assert CompletionCoverageReview.model_validate({'checks':[]}).additional_conditions==[]
    assert prepare_schema(original).native is None
    assert prepare_contract_schema(CompletionCoverageReview,'guided').native is None


def test_only_exact_completion_contract_gets_new_native_policy():
    from extraction.structured_contracts import AccuracyVerdict,CoverageReadResponse,RecheckVerdict,IssueAuditVerdict
    from core.planning_schema import Extraction,TurnPlan,TurnReview,AdvisoryDraft
    for contract in (AccuracyVerdict,CoverageReadResponse,RecheckVerdict,IssueAuditVerdict,Extraction,TurnPlan,TurnReview,AdvisoryDraft,CompletionInventory):
        assert prepare_contract_schema(contract)==prepare_schema(contract.model_json_schema())
    class CompletionCoverageReview(BaseModel):
        model_config=ConfigDict(extra='forbid')
        checks:list[StrictStr]
        additional_conditions:list[StrictStr]=[]
    assert prepare_contract_schema(CompletionCoverageReview).native is None


@pytest.mark.parametrize('decision',['covered','missing','not_required','uncertain'])
def test_gpt_wire_omitted_missing_feature_ids_is_never_filled_or_accepted(decision):
    inv=make_inventory(dispositions=('required','required'));r=review_for(condition_records(inv));raw=r.model_dump(mode='json')
    raw['checks'][0]['decision']=decision;raw['checks'][0].pop('missing_feature_ids')
    c=Client(response(json.dumps(raw,ensure_ascii=False)))
    with pytest.raises(ModelError) as error:request(GPTRuntime(client=c),schema=CompletionCoverageReview,review=True)
    assert error.value.kind=='response_schema' and any('missing_feature_ids:missing' in i for i in error.value.issues)
    assert c.calls[0]['text']['format']['strict'] is True


def test_gpt_completion_native_rejection_retains_existing_bounded_guided_fallback():
    r=review_for(condition_records(make_inventory(dispositions=('required','required'))))
    c=Client(api_error(400,code='invalid_json_schema'),response(r.model_dump_json()),response(r.model_dump_json()))
    runtime=GPTRuntime(client=c)
    assert request(runtime,schema=CompletionCoverageReview,review=True)==r
    assert request(runtime,schema=CompletionCoverageReview,review=True)==r
    assert [w['text']['format']['type'] for w in c.calls]==['json_schema','json_object','json_object']


@pytest.fixture(scope='module')
def historical():
    old=json.loads((ROOT/'fixtures/gpt_completion_conflict_replay.json').read_text(encoding='utf-8'))
    new=json.loads((ROOT/'fixtures/gpt_completion_mapping_v5_replay.json').read_text(encoding='utf-8'))
    assert sha256(old['source_text'].encode()).hexdigest()==new['source_sha256']
    return old,new


@pytest.mark.parametrize('index',[0,1])
def test_real_latest_receipts_cross_version_inventory_and_exact_criterion_evidence(historical,index):
    old,new=historical; text=old['source_text']; doc=new['candidate_requirements']; inv=CompletionInventory.model_validate(old['inventory'])
    r=CompletionCoverageReview.model_validate(new['rejected_reviews'][index]['review']);facts=condition_records(inv);active=features(doc)
    assert len(r.checks)==len(facts)==179 and not inventory_errors(inv,review_segments(text),active,{})
    # Latest inventory response was not logged. This is an explicitly cross-version replay.
    assert receipt_errors(r,facts,review_segments(text),active)
    assert not _auditor_receipt_errors(r,facts,review_segments(text),active)


def test_latest_actual_receipts_with_simulated_missing_links_and_confirmed_scope_reuse(historical):
    old,new=historical;text=old['source_text'];doc=new['candidate_requirements'];inv=CompletionInventory.model_validate(old['inventory']);r=CompletionCoverageReview.model_validate(new['rejected_reviews'][0]['review'])
    # Reproduce the *type* of missing links for the seven IDs in the actual retry log;
    # this is not the unavailable raw v4 inventory or an actual new model judgment.
    affected=set(new['retry_fact_ids']);by_check={c.fact_id:c for c in r.checks}
    for row in inv.segments:
        for i,f in enumerate(row.facts):
            if f'S{row.source_ref}-F{i}' in affected:f.disposition='other';f.feature_ids=[]
    facts=condition_records(inv);active=features(doc)
    assert not _auditor_receipt_errors(r,facts,review_segments(text),active)
    traces=[]
    def synthetic_inventory(p):
        rows=deepcopy(p['classification_scope'])
        for row in rows:
            for i,f in enumerate(row['facts']):
                fid=f"S{row['source_ref']}-F{i}"
                if fid not in p['disputed_fact_ids']:continue
                c=by_check[fid]; required=c.decision in ('covered','missing');f['disposition']='required' if required else 'other'
                if fid in p['mapping_disputed_fact_ids']:f['feature_ids']=sorted({b.feature_id for b in c.bindings}|set(c.missing_feature_ids))
                f['reason']='테스트의 독립 재분류 모의 응답'
        return CompletionInventory(segments=rows)
    def fresh(p):
        return CompletionCoverageReview(checks=[by_check[f['fact_id']].model_copy(deep=True) for f in p['source_conditions']])
    model=WireAdapter(inv,r,reclassify=synthetic_inventory,recheck=fresh);b=RecoveryBudget(5)
    a=CompletionAuditor(model,budget=b,trace=lambda k,v:traces.append((k,v)))
    problems=a.audit(text,doc)
    assert len(model.requests)==3 and b.remaining==4
    assert affected<=set(model.requests[2][0]['mapping_disputed_fact_ids'])
    verified=next(v for k,v in traces if k=='completion_coverage_verified');result=CompletionCoverageReview.model_validate(verified['review'])
    assert len(result.checks)==179 and not receipt_errors(result,verified['facts'],review_segments(text),active)
    assert problems and any(p['decision']=='missing' for p in problems)  # do not claim the candidate is semantically complete
    assert {c.fact_id:c for c in result.checks if c.fact_id not in affected}=={c.fact_id:c for c in r.checks if c.fact_id not in affected}
