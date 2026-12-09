"""Gemini 전송 계약과 기존 업무 검증기를 실제 구조화 모델로 함께 검사한다."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import ProjectState, Template
from extraction.semantic_reviewer import semantic_review_contract, _FIELD_AUDIT
from extraction.semantic_validator import field_audit_errors
from extraction.structured_contracts import AccuracyVerdict, CoverageVerdict, StructuredDraft, StructuredField
from providers.gemini.runtime import GeminiRuntime, GeminiSettings
from providers.gemini.adapter import GeminiExtractor
from tests.test_gemini_runtime import Client, response
from tests.test_gemini_recovery import api_error


def payload(phase='accuracy'):
    return {'field_audit_required': True, 'review_phase': phase,
            'source_text': '회원은 자료를 조회한다. 기록은 30일 보관한다.',
            'current_draft': [{'review_index':0,'path':'overview.summary','value':'회원 자료 조회'},
                              {'review_index':1,'path':'data_rules.storage_and_management','value':'60일 보관'}]}


def original_verdict(phase='accuracy', audit=None, issues=None):
    issues = [] if issues is None else issues
    result = {'valid':not issues, 'issues':issues, 'field_audit':{'0':'supported','1':'supported'} if audit is None else audit}
    result['missing_checks' if phase=='accuracy' else 'coverage'] = []
    return result


def request(raw, phase='accuracy', required=True):
    p=payload(phase); p['field_audit_required']=required
    prompt, schema=semantic_review_contract(phase,True)
    client=Client(response(raw if isinstance(raw,str) else json.dumps(raw,ensure_ascii=False)))
    runtime=GeminiRuntime(GeminiSettings('gemini-future-flash',None),client=client)
    events=[]
    value=runtime.request(p,'업무 검토',prompt,schema,review=True,trace=lambda k,v:events.append((k,v)))
    return value,client,events


def actual_checks(verdict):
    template=Template(Path(__file__).resolve().parents[1]/'templates'/'planning-template.json')
    draft=StructuredDraft(fields=[StructuredField(path='overview.summary',value='회원 자료 조회'),
                                 StructuredField(path='data_rules.storage_and_management',value='60일 보관')])
    return field_audit_errors(verdict,draft,template,ProjectState())


@pytest.mark.parametrize('phase,schema',[('accuracy',AccuracyVerdict),('combined',CoverageVerdict)])
def test_indexed_wire_preserves_actual_internal_contract(phase,schema):
    value,client,events=request(original_verdict(phase),phase)
    assert type(value) is schema
    assert value.field_audit.supported==[0,1] and not actual_checks(value)
    text=client.calls[0]['config']['system_instruction']
    assert _FIELD_AUDIT not in text and '단일 객체 형식' in text
    assert any(k=='gemini_field_audit_transport' for k,_ in events)
    assert all('thinking_config' not in c['config'] for c in client.calls)


@pytest.mark.parametrize('audit,expected',[
    ({'0':'supported'},'semantic_field_audit_incomplete:1'),
    ({'0':'supported','1':'supported','2':'supported'},'semantic_field_audit_invalid_or_duplicate_index:2'),
    ({'0':'supported','1':{'status':'problem','issue_indices':[8]}},'semantic_field_audit_invalid_issue_indices:1'),
    ({'0':'supported','1':{'status':'uncertain','reason':''}},'semantic_field_audit_uncertain_without_reason:1'),
])
def test_original_validator_still_rejects_incomplete_or_invalid_receipts(audit,expected):
    value,_,_=request(original_verdict(audit=audit))
    assert expected in actual_checks(value)


def issue():
    return {'kind':'distorted','description':'보관 기간이 다름','source_indices':[1],
            'targets':[{'path':'data_rules.storage_and_management','action':'upsert'}]}


def test_problem_receipt_preserves_issue_target_and_uncertainty():
    raw=original_verdict(audit={'0':{'status':'uncertain','reason':'문맥 확인 필요'},
                                '1':{'status':'problem','issue_indices':[0]}},issues=[issue()])
    value,_,_=request(raw)
    assert not actual_checks(value)
    assert value.issues[0].model_dump(mode='json',exclude_none=True)==AccuracyVerdict.model_validate({'valid':False,'issues':[issue()],'missing_checks':[]}).issues[0].model_dump(mode='json',exclude_none=True)
    assert value.field_audit.problems[0].field_index==1
    assert value.field_audit.uncertain[0].reason=='문맥 확인 필요'
    assert value.valid is False


def test_supported_cannot_hide_a_declared_conflicting_issue():
    value,_,_=request(original_verdict(issues=[issue()]))
    assert 'semantic_field_audit_conflicting_status:1' in actual_checks(value)


@pytest.mark.parametrize('audit',[{'01':'supported'}, {'-1':'supported'}, {'1.0':'supported'},
    {'１':'supported'}, {'1':{'status':'problem','issue_indices':[0],'reason':'extra'}},
    {'supported':[0,1],'problems':[],'uncertain':[]}, None])
def test_invalid_map_shape_or_index_rejected(audit):
    raw=original_verdict(); raw['field_audit']=audit
    with pytest.raises(ModelError) as err:
        request(raw)
    assert err.value.kind=='response_schema'


def test_duplicate_index_json_is_not_silently_overwritten():
    with pytest.raises(ModelError) as err:
        request('{"valid":true,"issues":[],"missing_checks":[],"field_audit":{"0":"supported","0":{"status":"problem","issue_indices":[0]},"1":"supported"}}')
    assert err.value.kind=='response_schema'


def test_non_audit_contract_keeps_original_null():
    raw=original_verdict();raw['field_audit']=None
    value,client,events=request(raw,required=False)
    assert value.field_audit is None and _FIELD_AUDIT in client.calls[0]['config']['system_instruction']
    assert not any(k=='gemini_field_audit_transport' for k,_ in events)


def test_adapter_recovers_schema_failure_and_same_http_request_separately():
    raw=original_verdict(audit={'0':'supported'})
    repaired=original_verdict(audit={'0':'supported','1':{'status':'problem','issue_indices':[0]}},issues=[issue()])
    client=Client(response(json.dumps(raw)),api_error(),response(json.dumps(repaired)))
    runtime=GeminiRuntime(GeminiSettings('gemini-future-flash',None),client=client)
    model=GeminiExtractor(); model.__dict__["runtime"]=runtime
    budget=RecoveryBudget(1)
    with patch('core.model_runtime.sleep'):
        value=run_model_stage(model.structured_review,payload(),AccuracyVerdict,'accuracy',budget=budget,check=actual_checks)
    assert not actual_checks(value) and not value.valid
    assert budget.remaining==0 and budget.transport_remaining==3
    assert client.calls[1]==client.calls[2] and client.calls[0]!=client.calls[1]


def test_real_fixed_form_coverage_transport_retry_keeps_original_scope_and_hashes():
    # 운영 양식 구조 제외와 실제 Provider 호출을 함께 검사한다. 모의 모델의 의미 성능을 평가하는 테스트는 아니다.
    from tests.test_token4_completion_optimization import payload as form_payload, make_semantic
    from storage.template_validator import indexed_structural_refs
    from extraction.semantic_reviewer import request_semantic_coverage
    from extraction.structured_contracts import CoverageReadResponse
    p=form_payload(); excluded=indexed_structural_refs(p)
    assert excluded
    wire=dict(p,source_segments=[s for s in p['source_segments'] if s['index'] not in excluded])
    raw=make_semantic(wire).model_dump_json()
    client=Client(api_error(),response(raw))
    runtime=GeminiRuntime(GeminiSettings('gemini-future-flash',None),client=client)
    budget=RecoveryBudget(1); events=[]
    trace=lambda k,v:events.append((k,v))
    def invoke(args):
        return request_semantic_coverage(lambda data,task,schema,review:runtime.request(data,'업무 검토',task,schema,review=review,trace=trace),args,trace=trace)
    with patch('core.model_runtime.sleep'):
        result=run_model_stage(invoke,p,CoverageReadResponse,'structured_review_coverage',budget=budget,trace=trace)
    assert set(r.source_ref for r in result.coverage)==set(s['index'] for s in p['source_segments'])
    assert client.calls[0]==client.calls[1]
    requests=[v for k,v in events if k=='gemini_request']
    assert len(requests)==2 and requests[0]==requests[1]
    assert requests[0]['source_segment_count']==len(wire['source_segments'])
    assert budget.remaining==1 and budget.transport_remaining==3
