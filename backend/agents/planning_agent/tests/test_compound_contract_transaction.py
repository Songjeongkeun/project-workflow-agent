# 원본 복합 요청을 기존 그래프에 전달하여 다중 필드의 일괄 반영과 실패 시 보존을 검증한다.
# 의미 해석 응답은 모의 값이므로 실제 모델의 복합 요청 성공을 증명하지 않는다.
import json
from pathlib import Path
from unittest.mock import patch
import pytest
from core.planning_schema import Cell, Row, TurnPlan, TurnOperation, TurnReview
from core.request_planning import RequestAction
from proposals.proposal_flow import digest
from tests.test_v1867_regression import ready_project
from tests.test_v1878_semantic_requests import semantic
from storage.template_validator import validate_template

FIX=json.loads((Path(__file__).parent/'fixtures/office_contract_regression.json').read_text(encoding='utf-8'))
TEXT=FIX['compound_request']


def test_actual_office_source_explicitly_assumes_provider_contract():
    validate_template(FIX['source'])
    assert 'JWT 액세스 토큰과 직원 및 총무 관리자 역할을 제공한다고 가정한다' in FIX['source']
    assert all(f'\n{n}. ' in TEXT for n in range(1,7))


@pytest.mark.parametrize('accepted',[True,False])
def test_original_six_item_request_changes_fields_atomically_through_graph(tmp_path,accepted):
    p,unused=ready_project(tmp_path);s=p.read()
    s.questions=[];s.deferred_questions=[];p.processor.assess=None
    for rid,row in list(s.rows.items()):
        if row.path=='release_scope.features' and row.label=='로그인':
            s.rows.pop(rid)
            for key in list(s.cells):
                if key.endswith('@'+rid):s.cells.pop(key)
            public=s.public_ids.pop(rid,None)
            if public:
                s.retired_public_ids.append(public)
                for key,cell in s.cells.items():
                    if key.partition('@')[0].endswith('.related_features'):
                        cell.value=[value for value in cell.value if value!=public]
    # 변경 처리의 저장 경계를 검사하는 최소 기존 상태. 최초 추출은 이 테스트 범위가 아니다.
    tech=f'R{s.next_row:04d}';s.next_row+=1
    s.rows[tech]=Row(path='release_scope.tech_stack',label='사내 OpenID Connect (OIDC), Authlib')
    data=next(rid for rid,row in s.rows.items() if row.path=='data_rules.fields')
    s.cells['release_scope.tech_stack.choice@'+tech]=Cell(value='사내 OpenID Connect (OIDC), Authlib',evidence=[])
    s.rows[tech].label='사내 OpenID Connect (OIDC), Authlib'
    s.cells['release_scope.tech_stack.area@'+tech]=Cell(value='authentication',evidence=[])
    s.cells['release_scope.service_components_and_integrations']=Cell(value='React, FastAPI, PostgreSQL, 사내 OIDC 제공자',evidence=[])
    s.cells['release_scope.access_install_and_run']=Cell(value='사내 계정으로 로그인한다',evidence=[])
    s.cells['policies.eligibility_and_permissions']=Cell(value='직원과 총무 관리자의 기존 권한',evidence=[])
    s.cells['data_rules.fields.source@'+data]=Cell(value='인증된 사내 계정',evidence=[])
    s.source_review_digest=digest(p.template.export(s));p._commit(s)
    before=p.template.export(p.read())
    semantic(p,[RequestAction(action='requirements',source_text=TEXT)])
    values=[('release_scope.tech_stack.choice',tech,'FastAPI 자체 토큰 발급(JWT), FastAPI Security, Depends, RBAC'),
            ('release_scope.tech_stack.reason',tech,'시연 환경에 사내 OIDC 제공자가 없어 서버가 직접 토큰을 발급한다'),
            ('release_scope.service_components_and_integrations',None,'React, FastAPI, PostgreSQL로만 구성합니다. 외부 연동은 없습니다.'),
            ('release_scope.access_install_and_run',None,'로그인 화면에서 사번을 입력하고 역할(직원 / 총무 관리자)을 골라 로그인한다'),
            ('policies.eligibility_and_permissions',None,'서버가 발급한 토큰의 서명, 만료 시각과 역할을 검증한다. 직원과 총무 관리자의 권한은 그대로입니다.'),
            ('data_rules.fields.source',data,'로그인한 사번'),
            ('release_scope.features.name','로그인','로그인'),
            ('release_scope.features.included_in_release','로그인',True),
            ('release_scope.features.behavior_and_value','로그인','로그인 화면에서 사번(필수)과 역할을 받아 토큰을 발급합니다.'),
            ('release_scope.features.done_criteria','로그인',['로그인하지 않고 다른 화면에 들어가면 로그인 화면으로 보냅니다.','로그아웃 버튼을 누르면 토큰을 지우고 로그인 화면으로 돌아갑니다.'])]
    p.processor.plan_turn=lambda payload:TurnPlan(intent='requirements',operations=[
        TurnOperation(action='replace' if (path+('@'+item if item else '')) in s.cells else 'record',
                      path=path,item=item,value=value,quotes=[TEXT],
                      previous_text=s.cells[path+('@'+item if item else '')].value
                      if (path+('@'+item if item else '')) in s.cells else None) for path,item,value in values])
    p.processor.review_turn=lambda payload:TurnReview(valid=accepted,issues=[] if accepted else ['전체 변경의 의미를 확인하지 못함'],reviewed_targets=payload['required_review_targets'])
    with patch('document.document_flow.generate_document',return_value={'docx':'mock','pdf':'mock','status':'pending'}):
        out=p.chat(TEXT)
    after=p.template.export(p.read())
    if not accepted:
        assert after==before
        assert any(a['status']=='failed' for a in out['actions'])
        return
    assert all(a['status']=='success' for a in out['actions']),out['message']
    assert 'OIDC' not in after['release_scope']['service_components_and_integrations']
    assert after['release_scope']['access_install_and_run']==values[3][2]
    assert after['policies']['eligibility_and_permissions']==values[4][2]
    assert any(f['name']=='로그인' and f['done_criteria']==values[-1][2] for f in after['release_scope']['features'])
    assert after['data_rules']['storage_and_management']==before['data_rules']['storage_and_management']
    assert after['release_scope']['out_of_scope']==before['release_scope']['out_of_scope']
    assert after['goals']==before['goals']
    unused.assert_not_called()
