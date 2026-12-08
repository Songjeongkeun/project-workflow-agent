"""Exercise the actual GPT adapter and common candidate construction, no API."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.object_contract import typed_contract
from core.planning_schema import IDENTITIES, Template
from extraction.semantic_correction import checked_semantic_draft, inspect_semantic_patch
from extraction.structured_candidate import apply_patch
from extraction.structured_contracts import StructuredDraft, StructuredField, StructuredPatch
from providers.factory import create_experiment_extractor
from providers.gpt.correction_contract import scoped_patch_contract
from providers.gpt.runtime import GPTSettings, GPTRuntime
from tests.test_gpt_runtime import Client, response

ROOT = Path(__file__).resolve().parents[1]
CRITERIA = 'release_scope.features.done_criteria'
NAME = 'release_scope.features.name'
PERMISSION = 'policies.eligibility_and_permissions'
REMOVE = 'data_rules.fields.source'


def target(path, key=None, action='upsert'):
    return dict(path=path, local_key=key, action=action)


@pytest.fixture
def payload():
    t = Template(ROOT/'templates/planning-template.json')
    draft = StructuredDraft(fields=[
        StructuredField(path=NAME, local_key='request', value='신청'),
        StructuredField(path=NAME, local_key='approve', value='승인'),
        StructuredField(path=REMOVE, local_key='code', value='직원 입력'),
    ])
    return dict(fields=t.fields, identities=IDENTITIES, repair_kind='semantic',
        source_text='직원은 신청한다.\n관리자는 승인한다.', previous_draft=draft.model_dump(mode='json'),
        repair_targets=[target(CRITERIA,'request'),target(CRITERIA,'approve'),
                        target(PERMISSION),target(REMOVE,'code','remove')])


def fact(field, value, refs=(0,), mode='set'):
    return dict(field=field, value=value, quotes=[], source_refs=list(refs), mode=mode)


def row(key, value, field='done_criteria', group='release_scope.features'):
    return dict(collection=group, key=key, facts=[fact(field,value)])


def valid_response():
    return dict(remove=[dict(group='data_rules.fields',key='code',fields=['source'])],
        upsert=dict(sections=[dict(section='policies',facts=[fact('eligibility_and_permissions','직원은 신청한다.')])],
                    rows=[row('request',['직원은 신청한다.']),row('approve',['관리자는 승인한다.'])]))


@pytest.mark.parametrize('mode',['auto','guided'])
def test_actual_gpt_wire_and_conversion_keep_distinct_targets(payload,mode):
    raw=valid_response()
    client=Client(response(json.dumps(raw,ensure_ascii=False)))
    model=create_experiment_extractor('gpt')
    model.runtime=GPTRuntime(GPTSettings(schema_mode=mode),client=client)
    original=deepcopy(payload)
    result=model.structured_correct(payload)
    assert payload==original and len(client.calls)==1
    assert {(f.path,f.local_key) for f in result.upsert}=={(PERMISSION,None),(CRITERIA,'request'),(CRITERIA,'approve')}
    assert [(r.path,r.local_key) for r in result.remove]==[(REMOVE,'code')]
    fmt=client.calls[0]['text']['format']
    assert fmt['type']==('json_schema' if mode=='auto' else 'json_object')
    if mode=='auto':
        wire=json.dumps(fmt['schema'],ensure_ascii=False)
        assert 'request' in wire and 'approve' in wire and 'ScopedGroup_' in wire
    assert 'repair_targets' in client.calls[0]['input'][1]['content']
    assert all(f.quotes for f in result.upsert)


@pytest.mark.parametrize('problem', ['wrong_key','public_id','wrong_field','wrong_group','wrong_action',
    'unapproved_removal','whole_row_remove','repeated_row','repeated_fact','repeated_remove','wrong_value_type'])
def test_schema_fails_closed_on_invalid_target_or_duplicate(payload,problem):
    raw=valid_response(); upsert=raw['upsert']; rows=upsert['rows']
    if problem=='wrong_key': rows[0]['key']='unknown'
    elif problem=='public_id': rows[0]['key']='FEAT-001'
    elif problem=='wrong_field': rows[0]['facts'][0]=fact('name','신청')
    elif problem=='wrong_group': rows[0]['collection']='data_rules.fields'
    elif problem=='wrong_action': raw['remove'].append(dict(group='release_scope.features',key='request',fields=['done_criteria']))
    elif problem=='unapproved_removal': raw['remove'][0]['fields']=['name']
    elif problem=='whole_row_remove': raw['remove'][0]['fields']=[]
    elif problem=='repeated_row': rows[1]['key']='request'
    elif problem=='repeated_fact': rows[0]['facts'].append(deepcopy(rows[0]['facts'][0]))
    elif problem=='repeated_remove': raw['remove'].append(deepcopy(raw['remove'][0]))
    elif problem=='wrong_value_type': rows[0]['facts'][0]['value']='not a list'
    with pytest.raises(ValidationError):
        scoped_patch_contract(payload).model_validate(raw)


def test_authorized_fields_are_bound_to_individual_rows_not_group_cartesian_product(payload):
    payload['repair_targets']=[target(CRITERIA,'request'),target(NAME,'approve')]
    schema=scoped_patch_contract(payload)
    raw=dict(remove=[],upsert=dict(sections=[],rows=[row('request',['신청']),row('approve','승인',field='name')]))
    assert schema.model_validate(raw)
    raw['upsert']['rows'][0]['facts']=[fact('name','신청')]
    with pytest.raises(ValidationError): schema.model_validate(raw)


def test_duplicate_response_recovery_uses_response_pool_not_semantic_pool(payload):
    invalid=valid_response();invalid['upsert']['rows'][1]['key']='request'
    client=Client(*(response(json.dumps(raw,ensure_ascii=False)) for raw in (invalid,valid_response())))
    model=create_experiment_extractor('gpt');model.runtime=GPTRuntime(client=client)
    budget=RecoveryBudget(3); events=[]
    result=run_model_stage(model.structured_correct,payload,StructuredPatch,'structured_correct',
        budget=budget,correction_response_recovery=True,trace=lambda n,d:events.append((n,d)))
    assert len(result.upsert)==3 and len(client.calls)==2
    assert budget.remaining==3 and budget.correction_response_remaining==1
    assert any(n=='model_stage_failure' and d['kind']=='response_schema' for n,d in events)


@pytest.mark.parametrize('provider',['claude','gemini','gpt'])
def test_unscoped_and_legacy_provider_contracts_remain_original(payload,provider,monkeypatch):
    if provider == 'gemini':
        monkeypatch.setenv('GEMINI_MODEL', 'gemini-3.7-flash')
    model=create_experiment_extractor(provider)
    _,old=typed_contract(payload['fields'],payload['identities'],indexed=True)
    if provider!='gpt':
        assert model.correction_response_contract(payload,old,indexed=True) is old
    assert model.correction_response_contract(dict(payload,repair_kind='structure'),old,indexed=False) is old
    unscoped=dict(payload);unscoped.pop('repair_targets')
    assert model.correction_response_contract(unscoped,old,indexed=True) is old


def test_scoped_contract_does_not_authorize_source_refs_or_semantics(payload):
    raw=valid_response();raw['upsert']['rows'][0]['facts'][0]['source_refs']=[999]
    client=Client(response(json.dumps(raw,ensure_ascii=False)))
    model=create_experiment_extractor('gpt');model.runtime=GPTRuntime(client=client)
    with pytest.raises(ModelError) as err:
        model.structured_correct(payload)
    assert err.value.kind=='candidate_validation' and 'invalid_initial_source_ref' in err.value.issues[0]


def test_checked_candidate_applies_once_and_keeps_exact_existing_diagnostics(payload):
    draft=StructuredDraft.model_validate(payload['previous_draft'])
    correction=StructuredPatch(upsert=[StructuredField(path=CRITERIA,local_key='request',value=['직원은 신청한다.'])])
    allowed={(CRITERIA,'request','upsert')}
    original=draft.model_copy(deep=True)
    expected=apply_patch(draft,correction)
    with patch('extraction.semantic_correction.apply_patch',wraps=apply_patch) as apply:
        actual,errors=checked_semantic_draft(draft,correction,allowed)
        assert apply.call_count==1
    assert not errors and actual==expected and draft==original
    for candidate, scope in [(correction,set()),(StructuredPatch(),allowed),
            (StructuredPatch(upsert=[*correction.upsert,correction.upsert[0].model_copy(update={'value':['changed']})]),allowed)]:
        after,errors=checked_semantic_draft(draft,candidate,scope)
        assert after is None and errors==inspect_semantic_patch(draft,candidate,scope) and errors


@pytest.fixture(scope='module')
def recorded_wire():
    wire=json.loads((ROOT/'tests/fixtures/gpt_final07_wire_corrections.json').read_text(encoding='utf8'))
    decoded=json.loads((ROOT/'tests/fixtures/gpt_final07_recovery_replay.json').read_text(encoding='utf8'))
    assert wire['source_sha256']==decoded['source_sha256']
    return wire,decoded


def test_recorded_final07_conflicting_response_and_actual_retry_through_gpt_adapter(recorded_wire):
    # The raw replies are historical. The second request scope is derived from
    # the five distinct permitted criterion targets, not claimed to be a saved
    # copy of the entire historical request.
    wire,recorded=recorded_wire
    t=Template(ROOT/'templates/planning-template.json')
    p=dict(fields=t.fields,identities=IDENTITIES,repair_kind='semantic',
        source_text=recorded['source'],previous_draft=recorded['initial'],
        repair_targets=[x for x in wire['first_targets'] if x['path']==CRITERIA])
    raw_duplicate,raw_retry=[r['response'] for r in wire['records'][1:]]
    assert wire['records'][1]['line']==104 and wire['records'][2]['line']==114
    # Previously the unrestricted wire contract accepted the conflicting
    # target and only the subsequent common patch validation rejected it.
    _,legacy=typed_contract(t.fields,IDENTITIES,indexed=True)
    assert legacy.model_validate(raw_duplicate)
    client=Client(*(response(json.dumps(raw,ensure_ascii=False)) for raw in (raw_duplicate,raw_retry)))
    model=create_experiment_extractor('gpt');model.runtime=GPTRuntime(client=client)
    budget=RecoveryBudget(3);events=[]
    actual=run_model_stage(model.structured_correct,p,StructuredPatch,'structured_correct',budget=budget,
        correction_response_recovery=True,trace=lambda n,d:events.append((n,d)))
    assert actual==StructuredPatch.model_validate(recorded['replies'][10]['response'])
    assert len(client.calls)==2 and len(actual.upsert)==5
    failure=next(d for n,d in events if n=='model_stage_failure')
    assert failure['kind']=='response_schema' and any('duplicate_semantic_upsert_target' in x for x in failure['issues'])
    assert budget.remaining==3 and budget.correction_response_remaining==1


# Import the existing verified test fixture; this integrates the actual GPT
# correction wire contract into the already established simulated final flow.
from tests.test_final07_structure_recovery import recorded


def test_scoped_contract_through_final07_full_simulated_handoff_and_documents(recorded,recorded_wire,tmp_path):
    from types import SimpleNamespace
    from core.object_contract import from_draft
    from core.planning_schema import ProjectState
    from extraction.structured_initial import ingest_initial
    from proposals.proposal_flow import record_source_review,handoff_status
    from document.document_flow import generate_document
    from tests.test_final07_document_pipeline import (FinalReviewSimulation,assert_verified,
        confirm_deferral,assert_documents)

    wire,_=recorded_wire
    class AdapterSimulation(FinalReviewSimulation):
        supports_scoped_completion_classification=True
        def __init__(self,case):
            super().__init__(case,'success')
            self.wire_calls=[]
        def structured_correct(self,p):
            expected=super().structured_correct(p)
            if not self.followup_requests:
                # Exact raw response line 73, not reconstructed from the target.
                raw=wire['records'][0]['response']
                assert {tuple((t['path'],t['local_key'],t['action'])) for t in p['repair_targets']}=={
                    tuple((t['path'],t['local_key'],t['action'])) for t in wire['first_targets']}
            else:
                # No recorded follow-up exists for the new partial candidate.
                # Serialize the explicitly simulated correction using the common
                # object format and exercise the real GPT response parser.
                assert not expected.remove
                raw={'remove':[],'upsert':from_draft(StructuredDraft(fields=expected.upsert)).model_dump(mode='json')}
            client=Client(response(json.dumps(raw,ensure_ascii=False)))
            adapter=create_experiment_extractor('gpt');adapter.runtime=GPTRuntime(client=client)
            actual=adapter.structured_correct(p)
            assert actual==expected
            self.wire_calls.extend(client.calls)
            return actual

    model=AdapterSimulation(recorded)
    processor=SimpleNamespace(model=model,template=recorded.t,fields=recorded.t.fields)
    original=ProjectState();events=[]
    result=ingest_initial(processor,original,recorded.text,'equipment.txt',budget=RecoveryBudget(),
                          trace=lambda n,d:events.append((n,d)))
    record_source_review(recorded.t,original,result)
    run=SimpleNamespace(result=result,processor=processor,model=model,events=events)
    assert len(model.wire_calls)==2
    assert all('ScopedGroup_' in json.dumps(c['text']['format'].get('schema',{}))
               or 'ScopedGroup_' in c['input'][0]['content'] for c in model.wire_calls)
    assert_verified(recorded,run)
    state=confirm_deferral(recorded,run)
    doc=recorded.t.export(state)
    path=tmp_path/'SCOPED_WIRE_SIM_requirements.json'
    path.write_text(json.dumps(doc,ensure_ascii=False),encoding='utf8')
    assert handoff_status(recorded.t,state)['status']=='ready'
    generate_document(path)
    assert_documents(path,doc)


def test_recorded_final05_empty_known_section_preserves_the_real_patch(recorded_wire):
    from core.object_contract import to_patch
    wire,recorded=recorded_wire
    f=wire['final05_empty_group'];t=Template(ROOT/'templates/planning-template.json')
    p=dict(fields=t.fields,identities=IDENTITIES,repair_targets=f['targets'])
    _,old=typed_contract(t.fields,IDENTITIES,indexed=True)
    draft=StructuredDraft(fields=[])
    expected=to_patch(old.model_validate(f['response']),draft,source_text=recorded['source'])
    schema=scoped_patch_contract(p)
    actual=to_patch(schema.model_validate(f['response']),draft,source_text=recorded['source'])
    assert actual==expected
    assert any(r['facts']==[] for r in f['response']['upsert']['sections'])


@pytest.mark.parametrize('kind',['unknown','nonempty','extra_key','invalid_row'])
def test_empty_group_compatibility_never_discards_unauthorized_content(payload,kind):
    raw=valid_response()
    if kind=='unknown': raw['upsert']['sections'].append(dict(section='unknown',facts=[]))
    elif kind=='nonempty': raw['upsert']['sections'].append(dict(section='release_scope',facts=[fact('supported_platforms',['web'])]))
    elif kind=='extra_key': raw['upsert']['sections'].append(dict(section='release_scope',facts=[],unexpected='value'))
    elif kind=='invalid_row': raw['upsert']['rows'].append(dict(collection='release_scope.features',key='',facts=[]))
    with pytest.raises(ValidationError): scoped_patch_contract(payload).model_validate(raw)
