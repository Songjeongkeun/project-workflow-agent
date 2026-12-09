"""Read-only query routing and compound request scope."""

import pytest
from core.action_routing import command_for, plan_actions
from core.read_queries import query_spec
from tests.test_v1867_regression import ready_project


@pytest.mark.parametrize('text,kind',[
 ('이용 권한 정책 알려줘','permissions'),('접근 권한 정책 알려줘','permissions'),
 ('수정된 보관 정책 보여줘','retention'),('변경된 보관 정책 보여줘','retention')])
def test_policy_reads_return_actual_content_without_mutation(tmp_path,text,kind):
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    assert query_spec(text)=={'kind':kind}
    out=p.chat(text)
    assert out['actions'][0]['status']=='success'
    doc=p.template.export(p.read())
    expected=doc['policies']['eligibility_and_permissions'] if kind=='permissions' else doc['data_rules']['storage_and_management']
    assert expected in out['message']
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


@pytest.mark.parametrize('name',['신청 취소','자료 검색','수량 조정'])
def test_shared_feature_scope(name):
    actions=plan_actions(name+' 기능의 완료 기준과 예외 처리를 보여줘')
    assert len(actions)==2
    assert all(query_spec(a['text']).get('subject')==name for a in actions)


def test_suggestion_read_not_generation(tmp_path):
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    assert command_for('현재 제안 보여줘.')=='/suggestions'
    out=p.chat('현재 제안 보여줘.')
    assert out['actions'][0]['status']=='success'
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


@pytest.mark.parametrize('scope',['전체','모든','프로젝트 전체'])
def test_explicit_global_scope(tmp_path,scope):
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    out=p.chat('신청 취소 기능의 완료 기준과 '+scope+' 예외 처리를 보여줘')
    assert [a['status'] for a in out['actions']]==['success','success']
    assert query_spec(scope+' 예외 처리 보여줘')=={'kind':'exceptions'}
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


@pytest.mark.parametrize('name',['재고 조정','출고 관리','입고 기록','광고 등록','자료 검색'])
def test_nouns_do_not_split_and_later_read_survives(tmp_path,name):
    text=name+' 기능의 완료 기준을 보여주고 기술 스택도 알려줘.'
    actions=plan_actions(text)
    assert len(actions)==2
    assert query_spec(actions[0]['text'])=={'kind':'criteria','subject':name}
    assert query_spec(actions[1]['text'])=={'kind':'technology'}
    p,m=ready_project(tmp_path);before=p.state_path.read_bytes()
    out=p.chat(text)
    assert [a['status'] for a in out['actions']]==['blocked','success']
    assert 'React' in out['message']
    assert p.state_path.read_bytes()==before
    m.assert_not_called()


def test_compound_not_single_read():
    assert query_spec('재고 조정 기능의 완료 기준을 보여주고 기술 스택도 알려줘.') is None
