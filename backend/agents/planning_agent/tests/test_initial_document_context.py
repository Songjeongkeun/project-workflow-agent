# 공식 긴 양식의 전체 문맥과 실제 실패 영수증의 제한된 복구를 검증한다.
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_schema import ProjectState, Template, IDENTITIES
from extraction.initial_strategy import initial_source_windows, initial_partitions
from extraction.semantic_reviewer import pending_accuracy_indices, merge_accuracy_retry
from extraction.semantic_validator import field_audit_errors
from extraction.structured_contracts import AccuracyVerdict, StructuredDraft
from extraction.structured_initial import ingest_initial
from extraction.completion_coverage import CompletionAuditor
from extraction.form_completion import preserve_form_completion
from providers.gpt.adapter import GPTExtractor
from storage.file_reader import windows
from storage.template_validator import validate_template, feature_completion_blocks

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture(scope='module')
def recorded():
    return json.loads((ROOT/'tests/fixtures/form_context_regression.json').read_text(encoding='utf-8'))

@pytest.fixture(scope='module')
def template():
    return Template(ROOT/'templates/planning-template.json')

def test_recorded_split_separates_policy_and_data_but_new_plan_keeps_full_source(recorded):
    text=recorded['source']
    assert sha256(text.encode()).hexdigest()==recorded['source_sha256']
    assert len(text)==9472
    validate_template(text)
    old=list(windows(text))
    assert [a for a,b in old]==recorded['windows']==[0,7197]
    assert any('보관 기간의 구체적인 길이는 명시되지 않았다' in str(f['value']) for f in recorded['first_draft']['fields'])
    assert '데이터 항목: 종료 시각' not in text[:old[0][1]]
    assert '데이터 항목: 종료 시각' in text[old[1][0]:]
    assert list(initial_source_windows(text))==[(0,len(text))]

@pytest.mark.parametrize('extra',[0,10000,60000])
def test_complete_form_uses_structure_not_character_threshold(recorded,extra):
    text=recorded['source'].replace('요약:', '요약: '+('문맥 보존 '*extra)+'\n  ',1)
    validate_template(text)
    events=[]
    assert list(initial_source_windows(text,trace=lambda e,d:events.append((e,d))))==[(0,len(text))]
    assert events[0][1]['source_window_count']==1

@pytest.mark.parametrize('text',['메모\n'*5000,'요구사항 명세서\n[개요]\n요약: '+('내용 '*6000),''])
def test_non_form_keeps_existing_windows(text):
    assert list(initial_source_windows(text))==list(windows(text))

def test_ingest_uses_complete_source_and_provider_rejection_preserves_state_and_budget(recorded,template):
    captured=[]
    class Stopped:
        def structured_extract(self,payload):
            captured.append(deepcopy(payload))
            raise ModelError('외부 한도에 따른 거절',kind='request_rejected')
    state=ProjectState();original=state.model_copy(deep=True);budget=RecoveryBudget()
    with pytest.raises(ModelError):
        ingest_initial(SimpleNamespace(model=Stopped(),template=template,fields=template.fields),state,
                       recorded['source'],budget=budget)
    assert len(captured)==1 and captured[0]['source_text']==recorded['source']
    assert captured[0]['previous_context']=='' and state==original
    assert budget.remaining==5 and budget.review_remaining==3

def test_field_partitions_preserve_full_source_without_overlapping_slots(recorded,template):
    payload=dict(source_text=recorded['source'],fields=template.fields,identities=IDENTITIES,existing={})
    parts=initial_partitions(payload)
    assert len(parts)==2 and all(p['source_text']==payload['source_text'] for p in parts)
    assert set(parts[0]['fields'])|set(parts[1]['fields'])==set(template.fields)
    assert not set(parts[0]['fields'])&set(parts[1]['fields'])

def test_long_form_preserves_all_fourteen_explicit_criteria_without_inventory(recorded):
    text=recorded['source'];blocks=feature_completion_blocks(text)
    assert len(blocks)==7
    fields=[{'path':'release_scope.features.name','local_key':str(n),'value':name,'quotes':[name]}
            for n,name in enumerate(blocks)]
    draft=preserve_form_completion(StructuredDraft.model_validate({'fields':fields}),{'source_text':text,'fields':{'release_scope.features.done_criteria':'list'}})
    assert draft._form_completion_preserved
    criteria=[f for f in draft.fields if f.path.endswith('done_criteria')]
    assert sum(len(f.value) for f in criteria)==14
    exported={'release_scope':{'features':[{'id':f'FEAT-{i:03d}','name':name,'done_criteria':blocks[name]}
                                          for i,name in enumerate(blocks)]}}
    auditor=CompletionAuditor(GPTExtractor());auditor.allow_form_completion=True
    with patch.object(auditor.model,'completion_inventory',side_effect=AssertionError('불필요한 재목록화')):
        assert auditor.audit(text,exported)==[]

@pytest.fixture
def receipt_case(recorded,template):
    draft=StructuredDraft.model_validate(recorded['second_draft'])
    prior=AccuracyVerdict.model_validate(recorded['bad_accuracy'])
    check=lambda v:field_audit_errors(v,draft,template,ProjectState())
    request={'current_draft':[f.model_dump() for f in draft.fields]}
    assert check(prior)==['semantic_field_audit_issue_target_mismatch:7']
    return prior,check,request

def test_actual_reference_mismatch_repair_keeps_all_real_semantic_findings(receipt_case):
    prior,check,request=receipt_case;snapshot=prior.model_copy(deep=True)
    assert pending_accuracy_indices(prior,check)==[7]
    reply=AccuracyVerdict(valid=True,issues=[],missing_checks=[],field_audit={'supported':[7],'problems':[],'uncertain':[]})
    result=merge_accuracy_retry(prior,reply,[7],request)
    assert not check(result) and prior==snapshot
    assert result.issues==prior.issues and result.missing_checks==prior.missing_checks
    assert not result.valid
    assert result.field_audit.problems==[prior.field_audit.problems[0]]

@pytest.mark.parametrize('code',['semantic_issue_invalid_source_index','semantic_field_audit_invalid_issue_indices:7',
    'semantic_field_audit_conflicting_status:0','semantic_field_audit_invalid_or_duplicate_index:7',
    'semantic_field_audit_incomplete:1,x','semantic_missing_checks_incomplete'])
def test_partial_repair_never_hides_other_validation_errors(receipt_case,code):
    prior,check,request=receipt_case
    assert pending_accuracy_indices(prior,lambda v:[*check(v),code])==[]

def test_empty_partial_reply_still_fails_closed(receipt_case):
    prior,check,request=receipt_case
    reply=AccuracyVerdict(valid=True,issues=[],missing_checks=[],field_audit={'supported':[],'problems':[],'uncertain':[]})
    assert merge_accuracy_retry(prior,reply,[7],request) is reply
    assert check(reply)

def test_actual_token_usage_and_errors_are_reproduced(recorded):
    usage=recorded['usage']
    assert len(usage)==16
    assert sum(u['input_tokens'] for u in usage)==468353
    assert sum(u['output_tokens'] for u in usage)==115980
    messages=str(recorded['failures'])
    for error in ('coverage_explicit_empty_unrelated_evidence','completion_coverage_incomplete_covered_binding',
                  'completion_coverage_invalid_fact_scope','semantic_recheck_false_positive_unrelated_evidence',
                  'semantic_field_audit_issue_target_mismatch:7'):
        assert error in messages


def test_mismatch_retry_runs_through_existing_shared_review_budget(recorded,receipt_case,template):
    from extraction.semantic_reviewer import SemanticReviewer
    prior,check,request=receipt_case
    reply=AccuracyVerdict(valid=True,issues=[],missing_checks=[],field_audit={'supported':[7],'problems':[],'uncertain':[]})
    calls=[]
    class Model:
        supports_separate_review_recovery=True
        def structured_review(self,payload):
            calls.append(deepcopy(payload))
            return prior if len(calls)==1 else reply
    budget=RecoveryBudget()
    reviewer=SemanticReviewer(Model(),template,template.fields,recorded['source'],0,{},budget,None)
    reviewer.separate_review_recovery=True
    reviewer.field_audit_required=True
    result=reviewer.call_review('accuracy',request,check)
    assert len(calls)==2 and calls[1]['retry_field_indices']==[7]
    assert not check(result) and not result.valid and result.issues==prior.issues
    assert budget.remaining==5 and budget.review_remaining==2
