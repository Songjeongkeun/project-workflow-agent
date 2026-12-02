# 계획 입력을 줄여도 독립 검토의 전체 문맥과 원문·기존값 보호가 유지되는지 확인한다.
from copy import deepcopy
from types import SimpleNamespace
import json
import pytest
from core.request_planning import routing_requirements, plan_request_actions, RequestPlan, RequestAction, RequestReview
from core.planning_schema import ProjectState
from core.model_runtime import RecoveryBudget, ModelError


def fixture():
    document={'overview':{'project_name':'공통 서비스'},'release_scope':{'features':[
        {'id':'FEAT-001','name':'내역 조회','included_in_release':True,'behavior_and_value':'직원은 자기 내역만 조회한다.',
         'done_criteria':['직원은 다른 직원 내역을 볼 수 없다.','정확히 2시간 전에는 취소할 수 있다.']}],
         'out_of_scope':['자동 승인'],'supported_platforms':['PC 웹'],'project_type':'업무용 웹','tech_stack':[{'area':'backend','choice':'FastAPI'}]},
        'policies':{'eligibility_and_permissions':'자기 내역만 조회','exceptions':[]},
        'data_rules':{'fields':[{'name':'상태','purpose':'진행 상태 표시','related_features':['내역 조회'],'required':False}],
                      'storage_and_management':'완료일로부터 60일 보관'}}
    state=ProjectState()
    processor=SimpleNamespace(template=SimpleNamespace(export=lambda _:deepcopy(document)))
    return processor,state,document


def accepted():return RequestReview(valid=True,issues=[],reviewed_action_indices=[0])


def test_projection_keeps_ids_names_and_false_values_without_mutation():
    p,s,d=fixture();before=deepcopy(d)
    compact=routing_requirements(d)
    assert d==before
    assert compact['release_scope']['features'][0]['id']=='FEAT-001'
    assert compact['release_scope']['features'][0]['behavior_and_value']==d['release_scope']['features'][0]['behavior_and_value']
    assert 'done_criteria' not in compact['release_scope']['features'][0]
    assert compact['release_scope']['out_of_scope']==['자동 승인']
    assert 'storage_and_management' in compact['available_sections']['data_rules']


def test_only_generator_is_compact_and_independent_review_sees_full_requirements():
    p,s,d=fixture();source='내역 조회 완료 기준을 알려줘.';seen=[]
    def generate(payload):
        seen.append(('plan',payload));return RequestPlan(actions=[RequestAction(action='read',source_text=source,query_kind='criteria',subject='FEAT-001')])
    def review(payload):
        seen.append(('review',payload));assert payload['requirements']==d;return accepted()
    p.plan_request=generate;p.review_request=review
    before=s.model_dump(mode='json');out=plan_request_actions(p,s,source)
    assert out[0]['query']=={'kind':'criteria','subject':'FEAT-001'}
    assert seen[0][1]['routing_context_mode']=='catalog'
    assert 'done_criteria' not in seen[0][1]['requirements']['release_scope']['features'][0]
    assert all(row[1]['source_text']==source for row in seen)
    assert s.model_dump(mode='json')==before


def test_rejected_compact_plan_retries_full_under_existing_shared_budget():
    p,s,d=fixture();source='내역 조회 완료 기준을 알려줘.';plans=[];reviews=[];budget=RecoveryBudget(1)
    def generate(payload):
        plans.append(payload);return RequestPlan(actions=[RequestAction(action='read',source_text=source,query_kind='criteria',subject='FEAT-001')])
    def review(payload):
        reviews.append(payload)
        if len(reviews)==1:return RequestReview(valid=False,issues=['needs_full_requirements'],reviewed_action_indices=[0])
        return accepted()
    p.plan_request=generate;p.review_request=review
    plan_request_actions(p,s,source,budget=budget)
    assert len(plans)==len(reviews)==2 and budget.remaining==0
    assert plans[0]['routing_context_mode']=='catalog'
    assert plans[1]['requirements']==d and 'routing_context_mode' not in plans[1]
    assert all(r['requirements']==d for r in reviews)


def test_no_budget_never_executes_rejected_plan_or_changes_state():
    p,s,d=fixture();source='내역 조회 완료 기준을 알려줘.';before=s.model_dump(mode='json')
    p.plan_request=lambda payload:RequestPlan(actions=[RequestAction(action='read',source_text=source,query_kind='criteria',subject='FEAT-001')])
    p.review_request=lambda payload:RequestReview(valid=False,issues=['scope_not_supported'],reviewed_action_indices=[0])
    with pytest.raises(ModelError):plan_request_actions(p,s,source,budget=RecoveryBudget(0))
    assert s.model_dump(mode='json')==before
