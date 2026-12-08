"""고정 TXT 추출 지침과 동일 후보 완료 영수증 복구, 제안 전송 방식의 회귀 검증."""
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest

from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.object_contract import EXTRACT_PROMPT, FIXED_FORM_GUIDANCE, initial_extract_prompt
from core.planning_logic import review_segments
from core.planning_schema import AdvisoryDraft, IDENTITIES, Template
from extraction.completion_coverage import (
    CompletionCoverageReview, CompletionReceipt, SourceCondition, SupplementalCondition,
    condition_records, features, receipt_errors, request_completion_coverage,
    request_completion_inventory,
)
from extraction.initial_strategy import initial_partitions
from planning_agent import ClaudeExtractor
from tests.test_claude_runtime import runtime_for, StatusError
from tests.test_stage2_slot_extraction import claude_message, decode_claude_payload, claude_system_text
from tests.test_token4_completion_optimization import ROOT, CRITERION, form, payload, document, make_inventory, make_review


def checked_payload():
    p = payload()
    inv = request_completion_inventory(lambda w,*a,**kw:make_inventory(w), p)
    p.update(source_conditions=condition_records(inv), candidate_requirements=document())
    return p


def verify(p, result):
    return receipt_errors(result, p['source_conditions'], review_segments(p['source_text']), features(p['candidate_requirements']))


def recovery(p, prior, **extra):
    return dict(p, recovery_feedback={'stage':'completion_coverage','kind':'candidate_validation',
        'issues':verify(p,prior),'previous_response':prior.model_dump(mode='json'), **extra})


def bad_missing(receipt):
    receipt.decision = 'missing'
    receipt.bindings = []
    receipt.missing_feature_ids = ['FEAT-999']


@pytest.mark.parametrize('variant',['form','natural','partial','malformed'])
def test_form_prompt_does_not_change_original_legacy_prompt(variant):
    text = form()
    if variant=='natural':text = '사용자는 기록을 조회할 수 있다.'
    elif variant=='partial':text = text[:len(text)//2]
    elif variant=='malformed':text = text.replace('[개요]','[없는 섹션]',1)
    prompt = initial_extract_prompt(text)
    assert prompt == (EXTRACT_PROMPT+'\n'+FIXED_FORM_GUIDANCE if variant=='form' else EXTRACT_PROMPT)
    assert '장비 관리자' not in FIXED_FORM_GUIDANCE
    assert 'feature_catalog' in FIXED_FORM_GUIDANCE
    assert '실제 사용하는 모든 명시 기능' in FIXED_FORM_GUIDANCE


def test_real_adapter_keeps_both_original_partitions_source_indices_and_feature_contract():
    template = Template(ROOT/'templates'/'planning-template.json')
    text = form()
    p = dict(payload(text),fields=template.fields,identities=IDENTITIES)
    class Captured(Exception):pass
    calls = []
    model = ClaudeExtractor()
    def capture(wire,prompt,schema,**kwargs):
        calls.append((wire,prompt,schema)); raise Captured
    model.request = capture
    parts = initial_partitions(p)
    assert [x['extraction_part'] for x in parts]==['core','dependent']
    for part in parts:
        with pytest.raises(Captured):model.structured_extract(part)
    assert all(FIXED_FORM_GUIDANCE in prompt for _,prompt,_ in calls)
    assert all(w['source_segments']==p['source_segments'] for w,_,_ in calls)
    assert all('source_text' not in w for w,_,_ in calls)
    groups = [set(w['groups']) for w,_,_ in calls]
    assert not groups[0]&groups[1]
    assert groups[0]|groups[1]=={k.rpartition('.')[0] for k in template.fields if k not in ('release_scope.features.id','release_scope.tech_stack.origin','user_experience.screens.id')}


def test_real_missing_feature_error_only_retries_invalid_receipt_and_preserves_all_other_decisions():
    p=checked_payload(); before=deepcopy(p); calls=[]; events=[]; first=[]
    def req(w,*args,**kwargs):
        calls.append(deepcopy(w)); result=make_review(w)
        if len(calls)==1:
            valid=[c for c in result.checks if c.bindings]
            bad_missing(valid[0]); valid[1].decision='missing'; valid[1].missing_feature_ids=['FEAT-001'];valid[1].bindings=[]
            first.append(result.model_copy(deep=True))
        return result
    budget=RecoveryBudget(1)
    result=run_model_stage(lambda w:request_completion_coverage(req,w,trace=lambda e,d:events.append((e,d))),p,
        CompletionCoverageReview,'completion_coverage',budget=budget,check=lambda r:verify(p,r))
    assert p==before and not verify(p,result)
    assert len(calls)==2 and budget.remaining==0
    retry=calls[1]; bad=next(c for c in first[0].checks if 'FEAT-999' in c.missing_feature_ids)
    assert retry['retry_fact_ids']==[bad.fact_id]
    assert retry['source_text']==p['source_text'] and retry['candidate_requirements']==p['candidate_requirements']
    assert retry['source_conditions']==p['source_conditions']
    assert len(retry['recovery_feedback']['previous_response']['checks'])==1
    final={c.fact_id:c for c in result.checks}
    assert all(final[c.fact_id]==c for c in first[0].checks if c.fact_id!=bad.fact_id)
    assert any(c.decision=='missing' for c in final.values())
    assert any(e=='completion_coverage_retry_scope' for e,_ in events)


@pytest.mark.parametrize('fault',['duplicate','unknown','bad_quote','missing_response','extra_invalid'])
def test_wrong_partial_retry_falls_back_to_full_within_shared_budget(fault):
    p=checked_payload(); calls=[]; events=[]
    def req(w,*args,**kwargs):
        calls.append(deepcopy(w)); r=make_review(w)
        if len(calls)==1:
            bad_missing(next(c for c in r.checks if c.bindings))
        elif len(calls)==2:
            assert 'retry_fact_ids' in w
            if fault=='duplicate':r.checks.append(r.checks[0].model_copy(deep=True))
            elif fault=='unknown':r.checks[0].fact_id='S999-F0'
            elif fault=='bad_quote':r.checks[0].source_quotes=['not in the source']
            elif fault=='missing_response':r.checks=[]
            else:
                r.additional_conditions=[SupplementalCondition(source_ref=999,
                    condition=SourceCondition(claim='추가',disposition='required',feature_ids=['FEAT-001'],quotes=['원문 없음'],reason='잘못된 인용'),
                    check=CompletionReceipt(fact_id='E0',decision='missing',bindings=[],missing_feature_ids=['FEAT-001'],source_quotes=['원문 없음'],reason='잘못된 인용'))]
        return r
    budget=RecoveryBudget(2)
    result=run_model_stage(lambda w:request_completion_coverage(req,w),p,CompletionCoverageReview,
        'completion_coverage',budget=budget,check=lambda r:verify(p,r),trace=lambda e,d:events.append((e,d)))
    assert not verify(p,result) and len(calls)==3 and budget.remaining==0
    assert 'retry_fact_ids' not in calls[2] and 'structural_source_refs' not in calls[2]
    assert any('completion_coverage_partial_retry_failed' in d.get('issues',[]) for e,d in events if e=='model_stage_failure')


@pytest.mark.parametrize('case',['duplicate','unknown','all_bad','all_valid','candidate_updated','other_stage','supplemental'])
def test_ambiguous_rejected_response_never_reuses_checks(case):
    p=checked_payload(); prior=make_review(p); kwargs={}
    if case!='all_valid':bad_missing(next(c for c in prior.checks if c.bindings))
    if case=='duplicate':prior.checks.append(prior.checks[0].model_copy(deep=True))
    elif case=='unknown':prior.checks[0].fact_id='S999-F0'
    elif case=='all_bad':
        for c in prior.checks:c.source_quotes=['bad quote']
    elif case=='candidate_updated':kwargs['candidate_updated']=True
    elif case=='other_stage':kwargs['stage']='different_stage'
    elif case=='supplemental':
        f=next(f for f in p['source_conditions'] if f['disposition']=='required')
        prior.additional_conditions=[SupplementalCondition(source_ref=f['source_ref'],condition=SourceCondition(
            claim='추가 판단',disposition='required',feature_ids=['FEAT-001'],quotes=f['quotes'],reason='독립 검토'),
            check=CompletionReceipt(fact_id='E0',decision='missing',bindings=[],missing_feature_ids=['FEAT-001'],source_quotes=f['quotes'],reason='미반영'))]
    request=recovery(p,prior,**kwargs); original=deepcopy(request); calls=[]
    result=request_completion_coverage(lambda w,*a,**kw:calls.append(w) or make_review(w),request)
    assert request==original and calls==[request] and not verify(p,result)
    assert 'retry_fact_ids' not in calls[0]


def test_budget_exhaustion_never_accepts_invalid_partial_review():
    p=checked_payload(); calls=[]
    def req(w,*a,**kw):
        calls.append(w); r=make_review(w)
        if len(calls)==1:bad_missing(next(c for c in r.checks if c.bindings))
        else:r.checks=[]
        return r
    budget=RecoveryBudget(1)
    with pytest.raises(ModelError):
        run_model_stage(lambda w:request_completion_coverage(req,w),p,CompletionCoverageReview,'completion_coverage',
            budget=budget,check=lambda r:verify(p,r))
    assert len(calls)==2 and budget.remaining==0


def test_new_valid_supplemental_condition_is_not_discarded_in_partial_retry():
    p=checked_payload(); prior=make_review(p); bad_missing(next(c for c in prior.checks if c.bindings)); calls=[]
    fact=next(f for f in p['source_conditions'] if f['disposition']=='required')
    condition=SourceCondition(claim='추가 독립 판단',disposition='required',feature_ids=['FEAT-001'],quotes=fact['quotes'],reason='독립 확인')
    extra=SupplementalCondition(source_ref=fact['source_ref'],condition=condition,check=CompletionReceipt(
        fact_id='E0',decision='missing',bindings=[],missing_feature_ids=['FEAT-001'],source_quotes=fact['quotes'],reason='누락'))
    def req(w,*a,**kw):
        calls.append(w); r=make_review(w);r.additional_conditions=[extra];return r
    result=request_completion_coverage(req,recovery(p,prior))
    assert len(calls)==1 and 'retry_fact_ids' in calls[0]
    assert not verify(p,result) and result.additional_conditions==[extra]


def test_actual_advisory_adapter_uses_existing_guided_contract_without_failed_native_request():
    draft=AdvisoryDraft(completion=[],technology=[],project_type=None,flow=None,exceptions=[])
    calls=[];events=[];model=ClaudeExtractor()
    def handler(**kw):
        calls.append(kw)
        if 'output_config' in kw:
            raise StatusError(400,'invalid_request_error','The compiled grammar is too large')
        return claude_message(draft.model_dump_json())
    model.runtime=runtime_for(handler); model._usage_trace=lambda e,d:events.append((e,d))
    budget=RecoveryBudget(1)
    result=run_model_stage(model.suggest,{},AdvisoryDraft,'advisory_proposal',budget=budget)
    assert result==draft and len(calls)==1 and budget.remaining==1
    assert 'output_config' not in calls[0] and '<response_schema>' in claude_system_text(calls[0])
    assert next(d for e,d in events if e=='claude_request')['output_mode_reason']=='adapter_schema_guided'


@pytest.mark.parametrize('raw',['not json','{"completion": 2}','{"completion": [], "completion": []}'])
def test_known_guided_path_still_rejects_invalid_contract(raw):
    model=ClaudeExtractor(); model.runtime=runtime_for(lambda **kw:claude_message(raw))
    with pytest.raises(ModelError) as exc:model.suggest({})
    assert exc.value.kind=='response_schema'
