import pytest
from core.planning_logic import explicit_list_replacement
from tests.test_v1862_regression import cell
from tests.test_v1866_regression import incident_state
from core.read_queries import stored_read_spec, read_message

@pytest.mark.parametrize('quote,new,allowed', [('1~50명으로 변경','정수 1~50',True),('50명으로 변경','500명',False),('50분으로 변경','50일',False),('60분에서 30분으로 변경','30분',True)])
def test_units(quote,new,allowed):
    assert explicit_list_replacement('정수 1~30',new,cell(quote).evidence,quote) == allowed

def test_direct_reads():
    t,s=incident_state()
    assert stored_read_spec(t,s,'전체 데이터 항목 보여줘.') == {'kind':'data'}
    spec=stored_read_spec(t,s,'FEAT-001과 관련된 예외 처리 보여줘.')
    assert spec == {'kind':'exceptions','subject':'FEAT-001'}
    assert read_message(t,s,'FEAT-001과 관련된 예외 처리 보여줘.',spec=spec)[1]=='success'

def test_criteria_only_count_change():
    from core.planning_schema import Row, TurnOperation, TurnPlan
    from core.planning_logic import Source, TurnResult
    from updates.release_dependencies import reconcile_release_feature_count
    t,s=incident_state()
    ids=[rid for rid,row in s.rows.items() if row.path=='release_scope.features']
    count=sum(len(s.cells[f'release_scope.features.done_criteria@{rid}'].value) for rid in ids)
    s.rows['R9998']=Row(path='release_plan.milestones',label='출시')
    key='release_plan.milestones.completion_criteria@R9998'
    s.cells[key]=cell(f'출시 포함 기능 {len(ids)}개와 완료 기준 {count}개 검증')
    result=TurnResult(state=s.model_copy(deep=True))
    path='release_scope.features.done_criteria'
    result.state.cells[f'{path}@{ids[0]}'].value.append('새 기준')
    source=Source('완료 기준을 추가해 줘.')
    plan=TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path=path,item=ids[0],value=['새 기준'],quotes=[source.text])])
    assert reconcile_release_feature_count(s,result,plan,source,0,len(source.text))
    assert result.state.cells[key].value == f'출시 포함 기능 {len(ids)}개와 완료 기준 {count+1}개 검증'
