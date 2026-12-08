"""v9 source-span and independent final binding evidence regression tests.

Model replies in this file are intentionally synthetic; the Python audit,
receipt validation, budget, cache and provider interfaces are real. No network.
"""
from copy import deepcopy
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import review_segments
from extraction.completion_coverage import (
    CompletionAuditor, CompletionInventory, CompletionCoverageReview,
    CompletionReceipt, CriterionBinding, SourceCondition, SourceConditionSegment,
    SupplementalCondition, condition_records, features, receipt_errors,
)
from extraction.completion_evidence import (
    CompletionBindingReview, binding_review_errors, binding_review_payload,
    BINDING_REVIEW_PROMPT, STAGE,
)

TEXT = '신청을 저장한 뒤 결과 목록을 표시한다.'
PARAPHRASE = '접수가 끝나면 처리 내역 화면을 보여 준다.'
WRONG = '종료 시각은 시작 시각보다 늦어야 한다.'
FID = 'FEAT-001'


def document(*criteria):
    return {'release_scope': {'features': [{'id': FID, 'name': '신청',
        'behavior_and_value': TEXT, 'included_in_release': True,
        'done_criteria': list(criteria or [PARAPHRASE])}]}}


def inventory(text=TEXT, *, disposition='required', ids=(FID,)):
    return CompletionInventory(segments=[SourceConditionSegment(source_ref=n,
        facts=[SourceCondition(claim='신청 후 결과 목록 표시', disposition=disposition,
            feature_ids=list(ids), quotes=[segment], reason='직접 조건')])
        for n, segment in enumerate(review_segments(text))])


def receipt(inv, doc, *, decision='covered'):
    active = features(doc)
    return CompletionCoverageReview(checks=[CompletionReceipt(fact_id=f['fact_id'],
        decision=decision, bindings=[CriterionBinding(feature_id=fid, criterion_index=i, criterion_quote=q)
            for fid in f['feature_ids'] for i, q in enumerate(active[fid]['done_criteria'])]
            if decision=='covered' else [], missing_feature_ids=list(f['feature_ids']) if decision=='missing' else [],
        source_quotes=f['quotes'], reason='모의 최초 검토 판단') for f in condition_records(inv)])


def supported(payload):
    return CompletionBindingReview(supported_ids=[b['binding_id'] for b in payload['bindings']], problems=[])


class Adapter:
    supports_completion_coverage = True
    supports_completion_binding_audit = True
    def __init__(self, *, decision='covered', respond=supported, inv=None, coverage=None):
        self.decision=decision; self.respond=respond; self.inv=inv; self.coverage=coverage
        self.calls=[]; self.binding_calls=[]; self.current_inv=None
    def completion_inventory(self, p):
        self.calls.append('inventory')
        self.current_inv=self.inv or inventory(p['source_text'])
        return self.current_inv.model_copy(deep=True)
    def review_completion_coverage(self, p):
        self.calls.append('coverage')
        if self.coverage: return self.coverage(p)
        return receipt(self.current_inv,p['candidate_requirements'],decision=self.decision)
    def review_completion_bindings(self, p):
        self.calls.append('bindings'); self.binding_calls.append(deepcopy(p))
        return self.respond(p)


@pytest.mark.parametrize('quotes,valid', [
    (['자료를 저장한다','결과를 표시한다'],True),
    (['자료를 저장한다; 결과를 표시한다'],True),
    (['자료를 저장한다; 결과를 표시한다; 별도 기록한다.'],True),
    (['자료','결과'],False),
    (['자료를 저장한다','결과'],False),
    (['자료','결과를 표시한다'],False),
    (['자료를','저장한다','결과를 표시한다'],False),
    (['별도 기록한다.'],False),
])
def test_full_original_quote_required_for_every_fact_span(quotes,valid):
    segments=['자료를 저장한다; 결과를 표시한다; 별도 기록한다.']
    fact={'fact_id':'S0-F0','source_ref':0,'claim':'저장과 표시','disposition':'required',
          'feature_ids':[FID],'quotes':['자료를 저장한다','결과를 표시한다']}
    d=document('자료 저장 후 결과 표시')
    c=CompletionReceipt(fact_id='S0-F0',decision='covered',source_quotes=quotes,reason='모의 검토',
        bindings=[CriterionBinding(feature_id=FID,criterion_index=0,criterion_quote='자료 저장 후 결과 표시')],
        missing_feature_ids=[])
    errors=receipt_errors(CompletionCoverageReview(checks=[c]),[fact],segments,features(d))
    assert bool(errors) != valid
    if not valid: assert 'completion_coverage_unanchored_fact_quote' in errors


@pytest.mark.parametrize('status',['insufficient','uncertain'])
def test_real_wrong_binding_is_blocked_on_independent_disagreement(status):
    # The original receipt is structurally correct but its only criterion is
    # unrelated to the source. The second, independent *synthetic* verdict
    # explicitly challenges it. No local word-overlap heuristic decides meaning.
    d=document(WRONG); inv=inventory(); old=deepcopy(d)
    assert not receipt_errors(receipt(inv,d),condition_records(inv),review_segments(TEXT),features(d))
    def disagree(p):
        assert p['feature_catalog'][0]['criteria']==[{'index':0,'text':WRONG}]
        assert p['source_facts'][0]['quotes']==[TEXT]
        return CompletionBindingReview(supported_ids=[],problems=[{'binding_id':'B0','status':status,
            'reason':'시간 순서만 있고 신청 후 결과 목록 표시가 없다.'}])
    m=Adapter(respond=disagree); budget=RecoveryBudget(5); events=[]
    a=CompletionAuditor(m,budget=budget,trace=lambda e,v:events.append((e,v)))
    for _ in range(2):
        with pytest.raises(ModelError) as err: a.audit(TEXT,d)
        assert err.value.failed_stage==STAGE
        assert f'completion_binding_semantic_{status}:S0-F0:{FID}' in err.value.issues
    assert m.calls==['inventory','coverage','bindings']
    assert budget.remaining==5 and d==old
    assert not any(e=='completion_binding_semantics_verified' for e,v in events)
    assert any(e=='completion_binding_review_disputed' for e,v in events)


def test_paraphrase_is_allowed_and_binding_payload_is_compact_read_only():
    d=document(PARAPHRASE); original=deepcopy(d); m=Adapter(); a=CompletionAuditor(m)
    assert a.audit(TEXT,d)==[]
    p=m.binding_calls[0]
    assert p['source_text']==TEXT and p['source_facts'][0]['claim']=='신청 후 결과 목록 표시'
    assert p['feature_catalog'][0]['criteria']==[{'index':0,'text':PARAPHRASE}]
    assert p['bindings']==[{'binding_id':'B0','fact_id':'S0-F0','feature_id':FID,'criterion_indices':[0]}]
    assert '모의 최초 검토 판단' not in str(p) and 'candidate_requirements' not in p
    assert d==original


def test_composite_and_multiple_features_preserve_every_exact_binding():
    d=document('접수를 저장한다.','결과 화면을 보여 준다.')
    other=deepcopy(d['release_scope']['features'][0]); other['id']='FEAT-002';other['name']='별도 처리'
    d['release_scope']['features'].append(other)
    inv=inventory(ids=(FID,'FEAT-002'))
    second=inv.segments[0].facts[0].model_copy(deep=True);second.claim='결과 화면 표시'
    inv.segments[0].facts.append(second)
    rev=receipt(inv,d); p=binding_review_payload(TEXT,review_segments(TEXT),condition_records(inv),rev.checks,features(d))
    assert len(p['source_facts'])==2 and len(p['feature_catalog'])==2 and len(p['bindings'])==4
    assert all(b['criterion_indices']==[0,1] for b in p['bindings'])
    assert all(len(f['criteria'])==2 for f in p['feature_catalog']) # dedupe across facts
    m=Adapter(inv=inv); assert CompletionAuditor(m).audit(TEXT,d)==[]
    assert m.binding_calls==[p]


def test_supplemental_conditions_are_challenged_too():
    inv=inventory(); d=document(); r=receipt(inv,d)
    additional=inv.segments[0].facts[0].model_copy(deep=True);additional.claim='새로 발견한 다른 명시 조건'
    extra=r.checks[0].model_copy(deep=True);extra.fact_id='E0'
    r.additional_conditions=[SupplementalCondition(source_ref=0,condition=additional,check=extra)]
    m=Adapter(inv=inv,coverage=lambda p:r.model_copy(deep=True))
    assert CompletionAuditor(m).audit(TEXT,d)==[]
    assert {b['fact_id'] for b in m.binding_calls[0]['bindings']}=={'E0','S0-F0'}


@pytest.mark.parametrize('status',['missing','uncertain'])
def test_unresolved_coverage_never_spends_independent_final_call(status):
    m=Adapter(decision=status); problems=CompletionAuditor(m).audit(TEXT,document())
    assert problems and m.calls==['inventory','coverage']


def test_ordinary_unresolved_candidate_delays_but_does_not_bypass_final_review():
    m=Adapter(); a=CompletionAuditor(m); d=document()
    assert a.audit(TEXT,d,verify_bindings=False)==[] and m.calls==['inventory','coverage']
    assert a.audit(TEXT,d)==[] and m.calls==['inventory','coverage','bindings']
    assert a.audit(TEXT,d)==[] and len(m.calls)==3


@pytest.mark.parametrize('change',['criterion','feature','source','new_auditor'])
def test_only_identical_evidence_in_same_auditor_is_reused(change):
    m=Adapter(); a=CompletionAuditor(m); d=document()
    assert a.audit(TEXT,d)==[] and a.audit(TEXT,d)==[]
    assert len(m.binding_calls)==1
    text=TEXT
    if change=='criterion':d['release_scope']['features'][0]['done_criteria'][0]+=' 처리 결과 확인.'
    elif change=='feature':d['release_scope']['features'][0]['name']='다른 명시 기능'
    elif change=='source':text='직원이 신청을 저장한 뒤 결과 목록을 표시한다.'
    else:a=CompletionAuditor(m)
    assert a.audit(text,d)==[] and len(m.binding_calls)==2


def test_no_required_bindings_never_requests_extra_review():
    m=Adapter(inv=inventory(disposition='other',ids=()),decision='not_required')
    assert CompletionAuditor(m).audit(TEXT,document())==[] and m.calls==['inventory','coverage']


@pytest.mark.parametrize('fault',['missing','unknown','duplicate','overlap','empty_reason'])
def test_binding_review_receipt_partition_is_exact(fault):
    p={'bindings':[{'binding_id':'B0'},{'binding_id':'B1'}]}
    r=supported(p)
    if fault=='missing':r.supported_ids.pop()
    elif fault=='unknown':r.supported_ids[0]='B999'
    elif fault=='duplicate':r.supported_ids.append('B0')
    elif fault=='overlap':r.problems=[{'binding_id':'B0','status':'uncertain','reason':'근거 부족'}]
    else:
        r=CompletionBindingReview(supported_ids=['B1'],problems=[{'binding_id':'B0','status':'uncertain','reason':' '}])
    # Validate assignment-made objects before direct structural testing.
    r=CompletionBindingReview.model_validate(r.model_dump(warnings=False))
    assert binding_review_errors(r,p)


@pytest.mark.parametrize('budget_start,expected_calls',[(0,1),(1,2),(5,2)])
def test_malformed_review_has_at_most_one_shared_budget_retry(budget_start,expected_calls):
    m=Adapter(respond=lambda p:CompletionBindingReview(supported_ids=['unknown'],problems=[]))
    budget=RecoveryBudget(budget_start)
    with pytest.raises(ModelError) as err: CompletionAuditor(m,budget=budget).audit(TEXT,document())
    assert err.value.failed_stage==STAGE
    assert len(m.binding_calls)==expected_calls and budget.remaining==budget_start-(expected_calls-1)


def test_invalid_review_can_recover_once_without_reextracting_or_reclassifying():
    calls=[]
    def response(p):
        calls.append(1)
        return CompletionBindingReview(supported_ids=[],problems=[]) if len(calls)==1 else supported(p)
    m=Adapter(respond=response); b=RecoveryBudget(2)
    assert CompletionAuditor(m,budget=b).audit(TEXT,document())==[]
    assert b.remaining==1 and m.calls==['inventory','coverage','bindings','bindings']
    assert m.binding_calls[1]['recovery_feedback']['stage']==STAGE


def test_advertised_binding_audit_without_method_fails_closed():
    m=Adapter();m.review_completion_bindings=None
    with pytest.raises(ModelError) as err:CompletionAuditor(m).audit(TEXT,document())
    assert err.value.failed_stage==STAGE and 'completion_binding_review_adapter_missing' in err.value.issues


def test_external_legacy_protocol_is_not_silently_enabled_as_new_managed_contract():
    # Existing third-party callback protocol remains backwards-compatible.
    class Legacy(Adapter):supports_completion_binding_audit=False
    m=Legacy(); assert CompletionAuditor(m).audit(TEXT,document())==[]
    assert m.calls==['inventory','coverage']


@pytest.mark.parametrize('provider',['claude','gpt','gemini'])
def test_all_managed_providers_default_to_original_workflow_but_retain_optional_contract(provider):
    from providers.factory import create_experiment_extractor
    model=create_experiment_extractor(provider); assert type(model).supports_completion_binding_audit is False
    p={'bindings':[{'binding_id':'B0'}]}; r=supported(p)
    with patch.object(model,'request',return_value=r) as call:
        assert model.review_completion_bindings(p)==r
    call.assert_called_once_with(p,BINDING_REVIEW_PROMPT,CompletionBindingReview,review=True)


def test_native_schema_compatibility_locally_for_gpt_and_gemini():
    from providers.gpt.schema_adapter import prepare_contract_schema
    from providers.gemini.schema_adapter import prepare_schema
    assert prepare_contract_schema(CompletionBindingReview).native is not None
    assert prepare_schema(CompletionBindingReview.model_json_schema(), 'auto').native is not None
    with pytest.raises(ValidationError): CompletionBindingReview.model_validate({'supported_ids':['B0']})
    with pytest.raises(ValidationError): CompletionBindingReview.model_validate({'supported_ids':[0],'problems':[]})


@pytest.mark.parametrize('provider',['claude','gpt','gemini'])
def test_default_managed_auditor_uses_existing_coverage_without_independent_call(provider):
    from providers.factory import create_experiment_extractor
    model = create_experiment_extractor(provider)
    inv = inventory()
    doc = document()
    budget = RecoveryBudget(5)
    with patch.object(model,'completion_inventory',return_value=inv) as classify, \
         patch.object(model,'review_completion_coverage',return_value=receipt(inv,doc)) as review, \
         patch.object(model,'review_completion_bindings',side_effect=AssertionError('unexpected optional call')) as independent:
        auditor = CompletionAuditor(model,budget=budget)
        assert auditor.audit(TEXT,doc) == []
        assert auditor.audit(TEXT,doc) == []
        classify.assert_called_once()
        review.assert_called_once()
        independent.assert_not_called()
    assert budget.remaining == 5
