"""고정 양식 구조 제외, 정확한 완료 기준 인용, 실패 영수증 부분 복구를 검증한다."""
from copy import deepcopy
from pathlib import Path
import json

import pytest
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_logic import review_segments
from extraction.completion_coverage import (
    CompletionAuditor, CompletionInventory, CompletionCoverageReview, CompletionReceipt,
    CriterionBinding, SourceCondition, SourceConditionSegment, SupplementalCondition,
    condition_records, features, inventory_errors, receipt_errors,
    request_completion_inventory, request_completion_coverage,
)
from extraction.semantic_reviewer import request_semantic_coverage, decode_coverage_read_response
from extraction.structured_contracts import CoverageReadResponse, CoverageReadEntry, CoverageReadFact
from storage.template_validator import validate_template, indexed_structural_refs
from planning_agent import ClaudeExtractor

ROOT = Path(__file__).resolve().parents[1]
CRITERION = '직원이 요청하면 기존 승인 대기 상태를 유지하고 결과를 화면에 표시한다.'


def form():
    text = (ROOT / 'templates/planning_initial_input.txt').read_text(encoding='utf-8-sig')
    text = text.replace('프로젝트명: ', '프로젝트명: 요청 서비스', 1)
    text = text.replace('요약: ', '요약:\n  [개요]\n  디자인 링크:\n  원문 내용은 유지해야 한다.', 1)
    text = text.replace('기능명: ', '기능명: 처리', 1)
    text = text.replace('핵심 동작: ', '핵심 동작: ' + CRITERION, 1)
    text = text.replace('완료 기준:\n- \n- ', '완료 기준:\n- 상태를 유지한다.\n- 결과를 화면에 표시한다.', 1)
    validate_template(text)
    return text.strip()


def payload(text=None):
    text = form() if text is None else text
    return {'source_text': text, 'source_segments': [{'index': i, 'text': s}
              for i, s in enumerate(review_segments(text))],
            'active_features': [{'id': 'FEAT-001', 'name': '처리', 'included_in_release': True}],
            'before_features': []}


def document():
    return {'release_scope': {'features': [{'id': 'FEAT-001', 'name': '처리',
        'included_in_release': True, 'priority': 'P0', 'behavior_and_value': CRITERION,
        'done_criteria': [CRITERION, '오류 시 기존 기록을 유지한다.']}]},
        'policies': {'eligibility_and_permissions': '직원만 가능'},
        'data_rules': {'fields': [{'name': '상태', 'related_features': []}]}}


def make_inventory(p):
    rows = []
    for s in p['source_segments']:
        required = '핵심 동작:' in s['text'] or s['text'].startswith('- 상태를') or s['text'].startswith('- 결과를')
        rows.append(SourceConditionSegment(source_ref=s['index'], facts=[SourceCondition(
            claim=s['text'], disposition='required' if required else 'other',
            feature_ids=['FEAT-001'] if required else [], quotes=[s['text']], reason='원문 확인')]))
    return CompletionInventory(segments=rows)


def make_review(p, *, missing=False):
    checks = []
    for f in p['source_conditions']:
        if 'retry_fact_ids' in p and f['fact_id'] not in p['retry_fact_ids']:
            continue
        req = f['disposition'] == 'required'
        bindings = []
        if req and not missing:
            bindings = [CriterionBinding(feature_id='FEAT-001', criterion_index=0,
                criterion_quote=p['candidate_requirements']['release_scope']['features'][0]['done_criteria'][0])]
        checks.append(CompletionReceipt(fact_id=f['fact_id'], decision=('missing' if missing else 'covered') if req else 'not_required',
            bindings=bindings, missing_feature_ids=['FEAT-001'] if req and missing else [],
            source_quotes=f['quotes'], reason='실제 기준 비교'))
    return CompletionCoverageReview(checks=checks)


def make_semantic(p):
    return CoverageReadResponse(coverage=[CoverageReadEntry(source_ref=s['index'], facts=[CoverageReadFact(
        description=s['text'], disposition='not_requirement', read_refs=[], reason='검토', missing_targets=[])])
        for s in p['source_segments']])


def test_structure_is_position_sensitive_and_never_drops_real_values_or_continuations():
    p = payload(); refs = indexed_structural_refs(p); seg = review_segments(p['source_text'])
    assert 0 in refs and 1 in refs
    assert len([i for i,s in enumerate(seg) if s == '[개요]']) == 2
    assert [i in refs for i,s in enumerate(seg) if s == '[개요]'] == [True, False]
    assert [i in refs for i,s in enumerate(seg) if s == '디자인 링크:'] == [False, True]
    for value in ['프로젝트명: 요청 서비스', '요약:', '완료 기준:', '- 상태를 유지한다.', '- 결과를 화면에 표시한다.']:
        assert seg.index(value) not in refs
    assert any(seg[i] == '팀명:' for i in refs)


@pytest.mark.parametrize('variant', ['natural','partial','wrong_title','wrong_index','wrong_segment','missing_header'])
def test_uncertain_or_non_form_input_never_uses_structure_shortcut(variant):
    p = payload(); text = p['source_text']
    if variant == 'natural': p = payload('직원은 예약할 수 있다.\n팀명:')
    elif variant == 'partial': p = payload(text[:len(text)//2])
    elif variant == 'wrong_title': p = payload(text.replace('요구사항 명세서', '다른 제목', 1))
    elif variant == 'wrong_index': p['source_segments'][0]['index'] = 99
    elif variant == 'wrong_segment': p['source_segments'][0]['text'] += ' 값'
    else: p = payload(text.replace('[개요]', '', 1))
    assert not indexed_structural_refs(p)


def test_inventory_restores_original_ids_and_validation_without_mutating_payload():
    p=payload(); original=deepcopy(p); seen=[]
    def req(wire, prompt, schema, **kw):
        seen.append(deepcopy(wire)); assert schema is CompletionInventory and kw['review']
        assert wire['source_text']==p['source_text']; return make_inventory(wire)
    result=request_completion_inventory(req,p)
    assert p==original and len(seen)==1 and len(seen[0]['source_segments'])<len(p['source_segments'])
    assert not inventory_errors(result,review_segments(p['source_text']),features(document()),{})
    assert {r.source_ref for r in result.segments}==set(range(len(p['source_segments'])))


def test_coverage_full_exact_quotes_and_all_facts_verified():
    p=payload(); inv=request_completion_inventory(lambda w,*a,**k:make_inventory(w),p)
    p.update(source_conditions=condition_records(inv),candidate_requirements=document()); original=deepcopy(p)
    calls=[]; events=[]
    def req(wire,prompt,schema,**kw):
        calls.append(deepcopy(wire)); assert '@verified_criterion' not in prompt
        return make_review(wire)
    result=request_completion_coverage(req,p,trace=lambda e,d:events.append((e,d)))
    assert p==original and calls[0]['source_text']==p['source_text']
    assert len(calls[0]['source_conditions'])<len(p['source_conditions'])
    assert not receipt_errors(result,p['source_conditions'],review_segments(p['source_text']),features(document()))
    assert all(b.criterion_quote==CRITERION for c in result.checks for b in c.bindings)
    assert events[-1][1]['local_structure_count'] >= 1


@pytest.mark.parametrize('fault',['first_ref','wrong_id','wrong_index','fake_quote','partial_quote','duplicate_structure','extra_structure'])
def test_wrong_reference_or_repeated_local_structure_rejected(fault):
    p=payload(); inv=request_completion_inventory(lambda w,*a,**k:make_inventory(w),p)
    p.update(source_conditions=condition_records(inv),candidate_requirements=document())
    def req(wire,*a,**k):
        response=make_review(wire)
        bound=[c for c in response.checks if c.bindings]
        if fault=='first_ref': bound[0].bindings[0].criterion_quote='@verified_criterion'
        elif fault=='wrong_id': bound[-1].bindings[0].feature_id='FEAT-999'
        elif fault=='wrong_index': bound[-1].bindings[0].criterion_index=1
        elif fault=='fake_quote': bound[0].bindings[0].criterion_quote='다른 내용'
        elif fault=='partial_quote': bound[0].bindings[0].criterion_quote=CRITERION[:12]
        elif fault=='duplicate_structure':
            f=next(f for f in p['source_conditions'] if f['source_ref'] in wire['structural_source_refs'])
            response.checks.append(CompletionReceipt(fact_id=f['fact_id'],decision='not_required',bindings=[],missing_feature_ids=[],source_quotes=f['quotes'],reason='중복'))
        else:
            ref=wire['structural_source_refs'][0]; condition=SourceCondition(claim='제목을 잘못 해석',disposition='required',feature_ids=['FEAT-001'],quotes=[p['source_segments'][ref]['text']],reason='오판')
            response.additional_conditions.append(SupplementalCondition(source_ref=ref,condition=condition,check=CompletionReceipt(fact_id='E0',decision='missing',bindings=[],missing_feature_ids=['FEAT-001'],source_quotes=condition.quotes,reason='오판')))
        return response
    if fault in ('duplicate_structure','extra_structure'):
        with pytest.raises(ModelError,match='다시 검토했어'):
            request_completion_coverage(req,p)
    else:
        result = request_completion_coverage(req,p)
        assert 'completion_coverage_invalid_criterion_binding' in receipt_errors(
            result,p['source_conditions'],review_segments(p['source_text']),features(document()))


def test_invalid_quote_retries_only_failed_receipt_and_keeps_shared_budget():
    p=payload(); inv=request_completion_inventory(lambda w,*a,**k:make_inventory(w),p)
    p.update(source_conditions=condition_records(inv),candidate_requirements=document()); calls=[]
    def req(wire,prompt,schema,**kw):
        calls.append(deepcopy(wire))
        response=make_review(wire)
        if len(calls)==1: next(c for c in response.checks if c.bindings).bindings[0].criterion_quote='@verified_criterion'
        return response
    budget=RecoveryBudget(1)
    result=run_model_stage(lambda args:request_completion_coverage(req,args),p,CompletionCoverageReview,'completion_coverage',budget=budget,
        check=lambda r:receipt_errors(r,p['source_conditions'],review_segments(p['source_text']),features(document())))
    assert len(calls)==2 and budget.remaining==0 and 'structural_source_refs' not in calls[1]
    assert calls[1]['source_conditions']==p['source_conditions']
    assert len(calls[1]['retry_fact_ids']) == 1
    assert len(calls[1]['recovery_feedback']['previous_response']['checks']) == 1
    assert not receipt_errors(result,p['source_conditions'],review_segments(p['source_text']),features(document()))


def test_semantic_coverage_restores_all_source_indices_and_missing_issue_is_preserved():
    p=payload(); seen=[]
    def req(w,*a,**kw):
        seen.append(w); result=make_semantic(w)
        f=next(e.facts[0] for e in result.coverage if e.facts[0].description.startswith('핵심 동작:'))
        f.disposition='unresolved'; f.reason='실제 누락'; f.missing_targets=[]
        return result
    raw=request_semantic_coverage(req,p); v=decode_coverage_read_response(raw,[])
    assert seen[0]['source_text']==p['source_text'] and len(seen[0]['source_segments'])<len(p['source_segments'])
    assert {e.source_ref for e in v.coverage}==set(range(len(p['source_segments'])))
    assert len(v.issues)==1 and not v.valid
    assert all(e.facts[0].disposition=='not_requirement' for e in v.coverage if e.source_ref in indexed_structural_refs(p))


@pytest.mark.parametrize('copies', [1, 2])
def test_redundant_structure_receipt_uses_local_decision(copies):
    p = payload()
    ref = min(indexed_structural_refs(p))
    entry = make_semantic(p).coverage[ref]
    entry.facts[0].description = '문서의 양식 제목'
    calls, events = [], []

    def request(wire, *args, **kwargs):
        calls.append(wire)
        result = make_semantic(wire)
        result.coverage.extend([entry] * copies)
        return result

    actual = request_semantic_coverage(request, p, trace=lambda name, data: events.append((name, data)))
    expected = request_semantic_coverage(lambda wire, *args, **kwargs: make_semantic(wire), p)
    assert actual == expected
    assert len(calls) == 1
    assert ('semantic_coverage_structure_receipt_reused', {'source_refs': [ref]}) in events


@pytest.mark.parametrize('fault', ['unresolved', 'represented', 'undecided', 'read_refs',
                                   'missing_targets', 'empty', 'extra_fact', 'different_receipt',
                                   'blank_description', 'blank_reason'])
def test_structure_receipt_with_different_judgment_or_evidence_requires_retry(fault):
    p = payload()
    ref = min(indexed_structural_refs(p))
    entry = make_semantic(p).coverage[ref]
    fact = entry.facts[0]
    if fault in {'unresolved', 'represented', 'undecided'}:
        fact.disposition = fault
    elif fault == 'read_refs':
        fact.read_refs = ['T0001']
    elif fault == 'missing_targets':
        from extraction.structured_contracts import SemanticTarget
        fact.missing_targets = [SemanticTarget(path='overview.summary', action='upsert')]
    elif fault == 'empty':
        entry.facts = []
    elif fault == 'extra_fact':
        entry.facts.append(fact.model_copy())
    elif fault == 'blank_description':
        fact.description = ' '
    elif fault == 'blank_reason':
        fact.reason = ' '

    def request(wire, *args, **kwargs):
        result = make_semantic(wire)
        result.coverage.append(entry)
        if fault == 'different_receipt':
            other = entry.model_copy(deep=True)
            other.facts[0].reason = '다른 판정 내용'
            result.coverage.append(other)
        return result

    with pytest.raises(ModelError) as error:
        request_semantic_coverage(request, p)
    assert error.value.issues == ('semantic_structure_duplicate_ref',)


@pytest.mark.parametrize('retry',['recovery_feedback','retry_source_refs'])
def test_semantic_retry_is_not_shortened(retry):
    p=payload(); p[retry]={'kind':'candidate_validation'} if retry=='recovery_feedback' else [1]; calls=[]
    request_semantic_coverage(lambda w,*a,**k:calls.append(w) or make_semantic(w),p)
    assert calls==[p]


class Adapter:
    supports_completion_coverage=True
    def __init__(self, missing=False): self.calls=[];self.missing=missing
    def completion_inventory(self,p):
        self.calls.append(('inventory',deepcopy(p)));return request_completion_inventory(lambda w,*a,**k:make_inventory(w),p)
    def review_completion_coverage(self,p):
        self.calls.append(('coverage',deepcopy(p)));return request_completion_coverage(lambda w,*a,**k:make_review(w,missing=self.missing),p)


def test_same_full_form_and_feature_rows_reuse_only_completion_audit():
    a=Adapter(); events=[]; auditor=CompletionAuditor(a,trace=lambda e,d:events.append((e,d))); d=document(); text=form()
    assert auditor.audit(text,d)==[]
    changed=deepcopy(d);changed['data_rules']['fields'][0]['related_features']=['FEAT-001']
    assert auditor.audit(text,changed)==[] and len(a.calls)==2
    assert a.calls[-1][1]['candidate_requirements']=={'release_scope':{'features':d['release_scope']['features']}}
    assert any(e=='completion_coverage_reused' for e,_ in events)
    changed['release_scope']['features'][0]['done_criteria'][0]+=' 결과를 별도로 기록한다.'
    assert auditor.audit(text,changed)==[] and len(a.calls)==3
    changed['release_scope']['features'][0]['priority']='P1'
    assert auditor.audit(text,changed)==[] and len(a.calls)==4


def test_missing_results_remain_missing_on_reuse_and_new_auditor_is_independent():
    a=Adapter(missing=True); audit=CompletionAuditor(a); d=document(); text=form()
    first=audit.audit(text,d); assert first and all(p['decision']=='missing' for p in first)
    d['data_rules']['fields'][0]['related_features']=['FEAT-001']
    assert audit.audit(text,d)==first and len(a.calls)==2
    CompletionAuditor(a).audit(text,d);assert len(a.calls)==4


@pytest.mark.parametrize('mode',['natural','followup','restricted'])
def test_legacy_or_followup_review_keeps_full_document(mode):
    a=Adapter(); audit=CompletionAuditor(a); d=document(); text=form()
    kwargs={}
    if mode=='natural':text='핵심 동작: '+CRITERION
    elif mode=='followup':kwargs['before']=deepcopy(d)
    else:kwargs['feature_ids']=['FEAT-001']
    audit.audit(text,d,**kwargs); assert a.calls[-1][1]['candidate_requirements']==d


def test_actual_claude_adapter_wire_and_response_restoration():
    from tests.test_claude_runtime import runtime_for
    from tests.test_stage2_slot_extraction import claude_message, decode_claude_payload
    from core.semantic_transport import expand_semantic_payload
    p=payload(); model=ClaudeExtractor(); calls=[]
    def handler(**kwargs):
        wire=expand_semantic_payload(decode_claude_payload(kwargs)); calls.append(wire)
        if 'source_conditions' in wire: response=make_review(wire)
        elif wire.get('coverage_read_contract'): response=make_semantic(wire)
        else: response=make_inventory(wire)
        return claude_message(response.model_dump_json())
    model.runtime=runtime_for(handler)
    inv=model.completion_inventory(p); p.update(source_conditions=condition_records(inv),candidate_requirements=document())
    result=model.review_completion_coverage(p)
    assert not receipt_errors(result,p['source_conditions'],review_segments(p['source_text']),features(document()))
    semantic=model.structured_review(dict(payload(),review_phase='coverage',coverage_read_contract=True,read_catalog=[]))
    assert len(semantic.coverage)==len(p['source_segments']) and len(calls)==3
    assert all('structural_source_refs' in w for w in calls)
