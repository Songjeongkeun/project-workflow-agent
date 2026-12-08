"""Schema conversion must preserve the original business contract."""
from copy import deepcopy
from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel,ConfigDict,StrictInt,StrictStr
from providers.gpt.schema_adapter import prepare_schema,schema_json
from core.object_contract import ObjectDraft,ObjectPatch,initial_slot_contract
from core.planning_schema import IDENTITIES,Template,Extraction,TurnPlan,TurnReview
from extraction.completion_coverage import CompletionInventory,CompletionCoverageReview
from extraction.structured_contracts import CoverageReadResponse,AccuracyVerdict,StructuredVerdict


class Inner(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name:StrictStr
    value:StrictInt|None=None
    flag:Literal['set']='set'


class Outer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    rows:list[Inner]


def walk(node):
    yield node
    for key in ('properties','$defs'):
        for child in node.get(key,{}).values():yield from walk(child)
    for child in node.get('anyOf',[]):yield from walk(child)
    if 'items' in node:yield from walk(node['items'])


def assert_native_constraints(native):
    assert native['type']=='object' and 'anyOf' not in native
    for node in walk(native):
        assert 'default' not in node and 'title' not in node and 'const' not in node
        if node.get('type')=='object':
            assert node['additionalProperties'] is False
            assert set(node['required'])==set(node['properties'])


def test_optional_nested_object_has_exact_presence_variants():
    schema=Outer.model_json_schema();saved=deepcopy(schema)
    plan=prepare_schema(schema);assert plan.native is not None,plan.reason
    assert schema==saved
    assert_native_constraints(plan.native)
    variants=plan.native['$defs']['Inner']['anyOf']
    assert {frozenset(v['required']) for v in variants}=={
        frozenset({'name'}),frozenset({'name','value'}),frozenset({'name','flag'}),frozenset({'name','value','flag'})}
    assert Outer.model_validate({'rows':[{'name':'x'}]}).rows[0].model_fields_set=={'name'}
    assert Outer.model_validate({'rows':[{'name':'x','value':None}]}).rows[0].model_fields_set=={'name','value'}


@pytest.mark.parametrize('contract',[ObjectDraft,ObjectPatch,CoverageReadResponse,CompletionInventory,StructuredVerdict])
def test_real_workflow_native_contracts(contract):
    original=contract.model_json_schema();snapshot=deepcopy(original);plan=prepare_schema(original)
    assert plan.native is not None,plan.reason
    assert_native_constraints(plan.native)
    assert original==snapshot


def test_actual_fixed_slot_schema_native_without_removing_fields_or_guidance():
    template=Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    contract=initial_slot_contract(template.fields,IDENTITIES)
    plan=prepare_schema(contract.model_json_schema());assert plan.native is not None,plan.reason
    assert_native_constraints(plan.native)
    def descriptions(node):return sorted(n['description'] for n in walk(node) if 'description' in n)
    assert descriptions(plan.native)==descriptions(plan.original)
    assert set(plan.native['properties'])==set(plan.original['properties'])


@pytest.mark.parametrize('contract',[AccuracyVerdict,CompletionCoverageReview,Extraction,TurnPlan,TurnReview])
def test_ambiguous_optional_contracts_use_full_guided_instead_of_semantic_change(contract):
    original=contract.model_json_schema();plan=prepare_schema(original)
    assert plan.native is None and plan.mode=='schema_guided_json'
    assert 'properties' in plan.original
    assert plan.original['properties'].keys()==original['properties'].keys()
    assert plan.original.get('required')==original.get('required')


@pytest.mark.parametrize('child',[{'type':'object','additionalProperties':{'type':'string'}},
    {'type':'string','minLength':1}, {'$ref':'https://other.invalid/s'}, {'type':'array'},
    {'type':'string','format':'custom'}, {'type':'string','oneOf':[{'type':'string'}]},
    {'type':'object','properties':{},'additionalProperties':True}, {'type':'string','enum':[]}])
def test_unsupported_schema_constraints_are_kept_in_guided_mode(child):
    original={'type':'object','properties':{'x':child},'required':['x'],'additionalProperties':False}
    plan=prepare_schema(original);assert plan.native is None and plan.original==original


def test_recursive_ref_falls_back_without_api():
    node={'type':'object','properties':{'child':{'$ref':'#/$defs/Node'}},'required':['child'],'additionalProperties':False}
    root={'type':'object','properties':{'node':{'$ref':'#/$defs/Node'}},'required':['node'],'additionalProperties':False,'$defs':{'Node':node}}
    assert prepare_schema(root).native is None


def test_reserved_field_names_are_not_removed():
    original={'type':'object','properties':{'title':{'type':'string','title':'metadata'},'default':{'type':'integer','default':1}},
              'required':['title','default'],'additionalProperties':False}
    plan=prepare_schema(original);assert plan.native is not None
    assert set(plan.native['properties'])=={'title','default'}
    assert 'title' not in plan.native['properties']['title']
