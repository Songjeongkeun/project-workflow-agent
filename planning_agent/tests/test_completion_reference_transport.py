"""Reference transport tests; real rejected receipts, simulated model decisions.

The raw SCOPED01 inventory is not recorded. Its four scoped facts are constructed
from the exact source and separate semantic ledger, not represented as API output.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest
from core.model_runtime import ModelError
from core.planning_logic import review_segments
from extraction.completion_coverage import (
    CompletionCoverageReview, CompletionInventory, features, receipt_errors,
    _scoped_inventory_errors,
)
from providers.gpt.adapter import GPTExtractor
from providers.gpt.runtime import GPTRuntime, GPTSettings
from tests.test_gpt_runtime import Client, response

ROOT = Path(__file__).resolve().parent


@pytest.fixture(scope='module')
def recorded():
    f = json.loads((ROOT/'fixtures/gpt_scoped01_source_receipt_replay.json').read_text(encoding='utf-8'))
    assert sha256(f['source_text'].encode()).hexdigest() == f['source_sha256']
    return f


def model_for(raw):
    c = Client(response(json.dumps(raw, ensure_ascii=False)))
    m = GPTExtractor()
    m.runtime = GPTRuntime(GPTSettings('gpt-6-luna'), client=c)
    return m, c


def compact(raw):
    return {**raw, 'checks': [
        {**{k: v for k, v in c.items() if k not in ('source_quotes', 'bindings')},
         'bindings': [{k: v for k, v in b.items() if k != 'criterion_quote'} for b in c['bindings']]}
        for c in raw['checks']]}


def payload(f, *, scoped=True):
    s = review_segments(f['source_text'])
    refs = {v['source_ref'] for v in f['source_conditions']}
    return {'source_text': f['source_text'],
            'source_segments': [{'index':i,'text':t} for i,t in enumerate(s) if not scoped or i in refs],
            'source_conditions': deepcopy(f['source_conditions']),
            'active_features': [{k:v for k,v in r.items() if k in ('id','name','included_in_release')}
                                for r in features(f['candidate_requirements']).values()],
            'before_features': [], 'candidate_requirements': deepcopy(f['candidate_requirements']),
            **({'classification_scope_review': True, 'classification_recheck': True} if scoped else {})}


@pytest.mark.parametrize('attempt',[0,1])
def test_real_rejected_receipt_uses_exact_preverified_anchors(recorded, attempt):
    f = recorded; p = payload(f); before = deepcopy(p)
    old = f['rejected_reviews'][attempt]
    segs = review_segments(f['source_text']); active = features(p['candidate_requirements'])
    assert receipt_errors(CompletionCoverageReview.model_validate(old), p['source_conditions'], segs, active) == ['completion_coverage_invalid_source_evidence']*4
    # Project the historical decisions onto the new wire shape; not a new model success.
    m, c = model_for(compact(old))
    r = m.review_completion_coverage(p)
    assert not receipt_errors(r, p['source_conditions'], segs, active)
    assert compact(r.model_dump(mode='json')) == compact(old)
    assert [v.source_quotes for v in r.checks] == [v['quotes'] for v in p['source_conditions']]
    assert p == before and len(c.calls) == 1
    fmt = c.calls[0]['text']['format']
    assert fmt['type']=='json_schema' and fmt['strict']
    assert 'source_quotes' not in fmt['schema']['$defs']['CompletionFactDecision']['properties']
    assert 'source_quotes' in fmt['schema']['$defs']['SupplementalDecision']['required']
    assert 'criterion_quote' not in fmt['schema']['$defs']['CriterionReference']['properties']
    for check in r.checks:
        for b in check.bindings:
            assert b.criterion_quote == active[b.feature_id]['done_criteria'][b.criterion_index]
    task = c.calls[0]['input'][0]['content']
    assert '원문 전체를 다시 읽어 source_conditions에 빠진' not in task
    assert 'checks에 source_quotes를 재출력하지 않는다' in task


@pytest.mark.parametrize('fault,code',[
    ('wrong_fact','completion_coverage_receipts_incomplete'),
    ('duplicate','completion_coverage_receipts_incomplete'),
    ('missing','completion_coverage_receipts_incomplete'),
    ('negative_index','completion_coverage_invalid_criterion_binding'),
    ('out_of_range','completion_coverage_invalid_criterion_binding'),
    ('wrong_target','completion_coverage_invalid_criterion_binding'),
])
def test_reference_transport_does_not_approve_invalid_decision_or_binding(recorded,fault,code):
    p = payload(recorded); raw = compact(recorded['rejected_reviews'][0]); raw = deepcopy(raw)
    if fault=='wrong_fact': raw['checks'][0]['fact_id']='S999-F0'
    elif fault=='duplicate': raw['checks'].append(deepcopy(raw['checks'][0]))
    elif fault=='missing': raw['checks'].pop()
    elif fault=='negative_index': raw['checks'][0]['bindings'][0]['criterion_index']=-1
    elif fault=='out_of_range': raw['checks'][0]['bindings'][0]['criterion_index']=999
    elif fault=='wrong_target': raw['checks'][0]['bindings'][0]['feature_id']='FEAT-999'
    m,c = model_for(raw)
    if fault=='wrong_fact':
        with pytest.raises(ModelError) as e: m.review_completion_coverage(p)
        assert code in e.value.issues
    else:
        r=m.review_completion_coverage(p)
        assert code in receipt_errors(r,p['source_conditions'],review_segments(p['source_text']),features(p['candidate_requirements']))
    assert len(c.calls)==1


def test_invalid_existing_anchor_never_copied(recorded):
    p=payload(recorded); p['source_conditions'][0]['quotes']=['원문에 없는 구절']
    m,c=model_for(compact(recorded['rejected_reviews'][0]))
    with pytest.raises(ModelError) as e: m.review_completion_coverage(p)
    assert e.value.kind=='request_payload' and not c.calls


def test_new_facts_still_require_independent_source_proof(recorded):
    p=payload(recorded,scoped=False); raw=deepcopy(compact(recorded['rejected_reviews'][0]))
    f=p['source_conditions'][0]; extra={k:v for k,v in f.items() if k not in ('fact_id','source_ref')}
    extra.update(claim='새로운 조건 주장',quotes=['존재하지 않는 인용문'])
    check=deepcopy(recorded['rejected_reviews'][0]['checks'][0]);check.update(fact_id='E0',source_quotes=extra['quotes'])
    for binding in check['bindings']:
        binding.pop('criterion_quote')
    raw['additional_conditions']=[{'source_ref':f['source_ref'],'condition':extra,'check':check}]
    m,c=model_for(raw);r=m.review_completion_coverage(p)
    errors=receipt_errors(r,p['source_conditions'],review_segments(p['source_text']),features(p['candidate_requirements']))
    assert errors and r.additional_conditions[0].condition.quotes==extra['quotes']
    assert len(c.calls)==1


def classification_case(recorded):
    p=payload(recorded); facts=p.pop('source_conditions')
    p.pop('candidate_requirements');p.pop('classification_scope_review');p.pop('classification_recheck')
    rows=[{'source_ref':f['source_ref'],'facts':[{k:v for k,v in f.items() if k not in ('fact_id','source_ref')}]} for f in facts]
    # Include an unrelated row fact and ensure it is not copied by the model.
    other=deepcopy(rows[0]['facts'][0]);other.update(claim='원래 별도 판단',disposition='other',feature_ids=[],reason='기존 별도 사실')
    rows[0]['facts'].append(other)
    p.update(classification_scope=rows,disputed_fact_ids=[f['fact_id'] for f in facts],mapping_disputed_fact_ids=[facts[0]['fact_id']])
    raw={'decisions':[dict(fact_id=f['fact_id'],disposition=f['disposition'],feature_ids=f['feature_ids'],reason='모의 독립 판단') for f in facts]}
    return p, raw


def test_scoped_classification_owns_only_mutable_decisions(recorded):
    p,raw=classification_case(recorded);before=deepcopy(p)
    m,c=model_for(raw);result=m.completion_inventory(p)
    assert isinstance(result,CompletionInventory) and len(c.calls)==1 and p==before
    for old,new in zip(p['classification_scope'],result.model_dump(mode='json')['segments']):
        assert old['source_ref']==new['source_ref'] and len(old['facts'])==len(new['facts'])
        for a,b in zip(old['facts'],new['facts']):
            assert a['quotes']==b['quotes'] and a['claim']==b['claim']
    assert result.segments[0].facts[1].model_dump(mode='json')==p['classification_scope'][0]['facts'][1]
    fmt=c.calls[0]['text']['format']
    assert fmt['type']=='json_schema' and set(fmt['schema']['$defs']['ClassificationDecision']['properties'])=={'fact_id','disposition','feature_ids','reason'}


@pytest.mark.parametrize('fault,code',[
    ('missing','completion_classification_scope_mismatch'),
    ('duplicate','completion_classification_scope_mismatch'),
    ('unrelated','completion_classification_scope_mismatch'),
    ('nonmapping','completion_classification_fact_identity_changed'),
])
def test_scoped_classification_rejects_scope_changes(recorded,fault,code):
    p,raw=classification_case(recorded)
    if fault=='missing':raw['decisions'].pop()
    elif fault=='duplicate':raw['decisions'].append(deepcopy(raw['decisions'][0]))
    elif fault=='unrelated':raw['decisions'][0]['fact_id']='S131-F1'
    else:raw['decisions'][1]['feature_ids']=['FEAT-999']
    m,c=model_for(raw)
    with pytest.raises(ModelError) as e: m.completion_inventory(p)
    assert code in e.value.issues and len(c.calls)==1


def test_final10_recorded_indices_restore_candidate_text_and_retain_classification_dispute():
    from extraction.completion_coverage import _route_exact_additional_conflicts, _additional_identity_errors

    log = json.loads((ROOT/'fixtures/gpt_final10_completion_reference.json').read_text(encoding='utf-8'))
    source = json.loads((ROOT/'fixtures/gpt_final08_explicit_links.json').read_text(encoding='utf-8'))['source']
    p = payload({**log, 'source_text': source}, scoped=False)
    before = deepcopy(p)
    segments = review_segments(source)
    active = features(p['candidate_requirements'])
    facts = p['source_conditions']
    old = CompletionCoverageReview.model_validate(log['rejected_review'])
    assert 'completion_coverage_invalid_criterion_binding' in receipt_errors(
        old, facts, segments, active, allow_classification_disputes=True, allow_feature_disputes=True)
    # Project only the recorded decisions and indices onto the new model format.
    # No semantic decision or later independent reclassification is simulated here.
    model, _ = model_for(compact(log['rejected_review']))
    result = model.review_completion_coverage(p)
    assert p == before
    assert not receipt_errors(result, facts, segments, active, allow_classification_disputes=True, allow_feature_disputes=True)
    assert _additional_identity_errors(result, facts)
    routed = _route_exact_additional_conflicts(result, facts, segments, active)
    assert not routed.additional_conditions
    assert routed.checks == result.checks
    assert receipt_errors(routed, facts, segments, active)
    assert not _additional_identity_errors(routed, facts)

    result.additional_conditions[0].condition.feature_ids = ['FEAT-001']
    result.additional_conditions[0].check.missing_feature_ids = ['FEAT-001']
    assert _route_exact_additional_conflicts(result, facts, segments, active).additional_conditions
