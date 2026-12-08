"""CONTRACT01 final accuracy replay. No real provider calls or credentials.

The recorded failing reply is never changed in the production runtime. Positive
replies constructed in these tests are explicitly hypothetical test inputs.
"""
from copy import deepcopy
from pathlib import Path
import json

import pytest
from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source
from core.planning_schema import Template, ProjectState, IDENTITIES
from extraction.structured_candidate import inspect_candidate, apply_patch
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, SemanticIssue,
    AccuracyVerdict, CoverageVerdict, issue_records)
from extraction.semantic_correction import actual_changes
from extraction.semantic_reviewer import (SemanticReviewer, accuracy_errors, coverage_errors,
    combine_reviews, coverage_ledger)
from extraction.semantic_validator import field_audit_errors
from providers.gpt.adapter import GPTExtractor
from providers.gpt.contract_guidance import guide_request, final_accuracy_missing_ids
from providers.gpt.schema_adapter import prepare_contract_schema, prepare_schema
from providers.gpt.runtime import GPTRuntime, GPTSettings
from tests.test_gpt_contract_guidance import decode
from tests.test_gpt_runtime import Client, response

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def case():
    f = json.loads((ROOT/'tests/fixtures/gpt_final_accuracy_replay.json').read_text(encoding='utf8'))
    source = Source(json.loads((ROOT/'tests/fixtures/gpt_mixed_progress_v7_replay.json').read_text(encoding='utf8'))['source'])
    assert source.digest == f['source_sha256']
    t = Template(ROOT/'templates/planning-template.json')
    base = ProjectState()
    candidate, report = inspect_candidate(t, base, StructuredDraft.model_validate(f['initial']), source, 0, len(source.text))
    assert not report.issues
    draft = report.normalized
    for p in f['patches']:
        candidate, report = inspect_candidate(t, base, apply_patch(draft, StructuredPatch.model_validate(p['patch'])), source, 0, len(source.text))
        assert not report.issues
        assert actual_changes(draft, report.normalized) == p['changes']
        draft = report.normalized
    previous = [SemanticIssue.model_validate(x) for x in f['previous']]
    for issue, iid in zip(previous, f['previous_ids'], strict=True):
        issue._stable_id = iid
    coverage = CoverageVerdict.model_validate(f['coverage'])
    accuracy = AccuracyVerdict.model_validate(f['accuracy'])
    return f,source,t,candidate,draft,previous,coverage,accuracy


def reviewer(case, client, mode='auto', budget=0):
    _,source,t,*_ = case
    m = GPTExtractor.__new__(GPTExtractor)
    m.runtime = GPTRuntime(GPTSettings('gpt-6-luna',schema_mode=mode),client=client)
    return SemanticReviewer(m,t,t.fields,source.text,0,{'previous_context':'','identities':IDENTITIES},RecoveryBudget(budget),None)


def request_payload(case):
    f,source,t,candidate,draft,previous,coverage,accuracy=case
    r=reviewer(case,Client())
    return dict(r.scoped_request(candidate,draft,f['patches'][-1]['changes'],previous),
                review_phase='accuracy',verification_kind='final',field_audit_required=True,
                missing_issues=issue_records(coverage.issues),coverage_ledger=coverage_ledger(coverage))


def test_real_failed_contract_and_three_patches(case):
    f,source,t,candidate,draft,previous,coverage,accuracy=case
    out=t.export(candidate.state)
    assert [len(x['done_criteria']) for x in out['release_scope']['features']]==[10,7,8,7,8]
    assert not coverage.issues and not coverage_errors(coverage,source.text,t,draft,candidate.state,coverage_only=True)
    assert not field_audit_errors(accuracy,draft,t,candidate.state)
    assert accuracy_errors(accuracy,coverage,source.text,t,draft,candidate.state)==[
        'semantic_missing_check_invalid_id_or_reason','semantic_missing_checks_incomplete']
    assert len(accuracy.issues)==5 and all(i.kind=='relation' for i in accuracy.issues)
    assert [c.issue_id for c in accuracy.missing_checks]==f['previous_ids']


@pytest.mark.parametrize('mode',['auto','guided'])
def test_actual_final_request_replay_preserves_real_common_rejection(case,mode):
    f,source,t,candidate,draft,previous,coverage,accuracy=case
    client=Client(response(json.dumps(f['coverage_raw'],ensure_ascii=False)),
                  response(json.dumps(f['accuracy'],ensure_ascii=False)))
    r=reviewer(case,client,mode)
    with pytest.raises(ModelError) as err:
        r.full_review(candidate,draft,f['patches'][-1]['changes'],previous,final=True)
    assert len(client.calls)==2
    assert {'semantic_missing_check_invalid_id_or_reason','semantic_missing_checks_incomplete'}<=set(err.value.issues)
    wire=decode(client.calls[-1])
    assert wire==request_payload(case)
    assert wire['missing_issues']==[]
    assert [i['issue_id'] for i in wire['previous_issues']]==f['previous_ids']
    sys=client.calls[-1]['input'][0]['content']
    assert 'missing_checks=[]' in sys and '기계적으로 교차 연결하지 않는다' in sys
    assert '기능별 데이터 사용 근거가 별도로 있을 때' in sys
    fmt=client.calls[-1]['text']['format']
    assert fmt['type']==('json_schema' if mode=='auto' else 'json_object')
    if mode=='auto':
        assert fmt['schema']['properties']['missing_checks']['maxItems']==0
    else:
        assert '"maxItems":0' in sys


@pytest.mark.parametrize('mode',['auto','guided'])
def test_recorded_response_invalid_but_other_issues_preserved(case,mode):
    jsonschema=pytest.importorskip('jsonschema')
    f,source,t,candidate,draft,previous,coverage,accuracy=case
    p=request_payload(case); original=AccuracyVerdict.model_json_schema()
    plan=prepare_contract_schema(AccuracyVerdict,mode,payload=p)
    schema=plan.native if mode=='auto' else plan.original
    assert schema is not None
    jsonschema.Draft202012Validator.check_schema(schema)
    v=jsonschema.Draft202012Validator(schema)
    bad=list(v.iter_errors(f['accuracy']))
    assert len(bad)==1 and list(bad[0].path)==['missing_checks']
    hypothetical=accuracy.model_copy(deep=True)
    hypothetical.missing_checks=[]
    # This input only repairs the response contract, not the five findings.
    assert not list(v.iter_errors(hypothetical.model_dump(mode='json')))
    assert not accuracy_errors(hypothetical,coverage,source.text,t,draft,candidate.state)
    assert not field_audit_errors(hypothetical,draft,t,candidate.state)
    combined=combine_reviews(coverage,hypothetical)
    assert not combined.valid and combined.issues==accuracy.issues
    assert AccuracyVerdict.model_json_schema()==original


@pytest.mark.parametrize('mode',['auto','guided'])
@pytest.mark.parametrize('ids',[[],['current-a'],['current-a','current-b']])
def test_exact_current_scope_not_history(case,mode,ids):
    jsonschema=pytest.importorskip('jsonschema')
    p=request_payload(case);p['missing_issues']=[{'issue_id':i} for i in ids]
    snapshot=deepcopy(p)
    plan=prepare_contract_schema(AccuracyVerdict,mode,payload=p)
    schema=plan.native if mode=='auto' else plan.original
    v=jsonschema.Draft202012Validator(schema)
    good={'valid':True,'issues':[],'missing_checks':[{'issue_id':i,'status':'confirmed','locations':[],'reason':'test'} for i in ids],
          'field_audit':{'supported':[],'problems':[],'uncertain':[]}}
    assert not list(v.iter_errors(good))
    assert final_accuracy_missing_ids(p)==ids and p==snapshot
    bad=deepcopy(good);bad['missing_checks'].append({'issue_id':'previous-only','status':'confirmed','locations':[],'reason':'test'})
    assert list(v.iter_errors(bad))
    if ids:
        bad=deepcopy(good);bad['missing_checks'][0]['issue_id']='previous-only'
        assert list(v.iter_errors(bad))
        bad=deepcopy(good);bad['missing_checks'].pop()
        assert list(v.iter_errors(bad))
    for missing in (True,False):
        bad=deepcopy(good)
        if missing: bad.pop('field_audit')
        else: bad['field_audit']=None
        assert list(v.iter_errors(bad))


@pytest.mark.parametrize('mutation',[
    {'verification_kind':'initial', 'current_draft':None}, {'review_phase':'recheck'}, {'missing_issues':None},
    {'missing_issues':[{}]}, {'missing_issues':[{'issue_id':''}]},
    {'missing_issues':[{'issue_id':'x'},{'issue_id':'x'}]},
])
def test_other_or_invalid_request_scope_keeps_existing_contract(case,mutation):
    p=dict(request_payload(case),**mutation)
    assert final_accuracy_missing_ids(p) is None
    assert prepare_contract_schema(AccuracyVerdict,payload=p)==prepare_schema(AccuracyVerdict.model_json_schema())
    wire,task=guide_request(p,'task','AccuracyVerdict',review=True)
    assert wire is p
    # Common business policy is independent of the final-only receipt scope.
    assert '기계적으로 교차 연결하지 않는다' in task
    assert '이전 오류 ID는 현재 missing_issues에도' not in task
    assert 'missing_checks=[]' not in task


def test_optional_audit_presence_is_not_changed_when_not_required(case):
    p=dict(request_payload(case),field_audit_required=False)
    plan=prepare_contract_schema(AccuracyVerdict,payload=p)
    assert plan.native is None and 'field_audit' not in plan.original['required']
    assert plan.original['properties']['field_audit']==prepare_schema(AccuracyVerdict.model_json_schema()).original['properties']['field_audit']
    assert plan.original['properties']['missing_checks']['maxItems']==0
