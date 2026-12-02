"""V18.67 routing, dependency, repair-scope, response and artifact regressions."""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.action_routing import command_for, plan_actions
from core.natural_commands import resolve_natural
from core.planning_schema import TurnOperation, TurnPlan, TurnRepair
from core.user_response import artifact_rows, section_lines
from document.document_flow import document_paths, document_status
from main import Project, print_artifact_paths
from planning_agent import build_processor
from planning_graph import action_dependencies
from proposals.proposal_policy import explicit_recommendation, recommendation_scope
from tests.test_v1866_regression import incident_state
from updates.answer_flow import reviewed_relation_repair_targets
from updates.turn_repair import patch_turn_plan


def ready_project(tmp_path):
    template,state=incident_state()
    model=Mock(side_effect=AssertionError('command/read path must not call model'))
    processor=build_processor(template,model,plan_turn=model,review_turn=model,
        assess=model,suggest=model,require_semantic_audits=False,
        require_quality_audits=False)
    project=Project(tmp_path,'V1867',template,processor,diagnostics=True)
    project._commit(state,'기존 원문')
    docx,pdf,review=document_paths(project.output_path)
    docx.write_bytes(b'mock docx')
    pdf.write_bytes(b'%PDF-mock')
    review.write_text(json.dumps({
        'status':'pending',
        'requirements_sha256':sha256(project.output_path.read_bytes()).hexdigest(),
        'docx_sha256':sha256(docx.read_bytes()).hexdigest(),
        'pdf_sha256':sha256(pdf.read_bytes()).hexdigest(),
        'generated_at':'2026-11-30T00:00:00+00:00','approved_at':None,
    }),encoding='utf-8')
    return project,model


@pytest.mark.parametrize('text',[
    '보류한 질문에 답변할게','보류된 질문에 이제 답변하겠습니다',
    'Q0001 질문에 답변할래',
])
def test_deferred_answer_intent_reopens_instead_of_extracting(text):
    template,state=incident_state()
    assert command_for(text)=='@resolve'
    command,error=resolve_natural(text,state,template)
    assert error is None and command=='/resume Q0001'


def test_optional_improvement_request_reaches_requested_policy_scope():
    text='선택적인 개선 사항을 제안해 줘'
    template,state=incident_state()
    request=explicit_recommendation(text)
    scope=recommendation_scope(request,template.export(state))
    assert command_for(text)=='/propose'
    assert request==text and scope.request==text
    assert {'T','E','L','S','P','F'} <= set(scope.kinds)
    assert 'release_scope.features.' in scope.patch_prefixes


def test_required_gap_request_does_not_authorize_optional_scope():
    text='필수 요구사항 중 부족한 부분을 제안해 줘'
    assert command_for(text)=='/propose'
    assert explicit_recommendation(text) is None


def test_compound_edit_has_explicit_dependencies():
    actions=action_dependencies(plan_actions(
        '보관 기간을 60일로 변경하고 수정된 보관 정책과 기술 스택을 보여주고 기획서 상태도 알려줘.'))
    assert [a['id'] for a in actions]==['A1','A2','A3','A4']
    assert actions[0]['depends_on']==[]
    assert [a['depends_on'] for a in actions[1:]]==[['A1'],['A1'],['A1']]
    assert [a['command'] for a in actions]==[None,'@read','@read','/document-status']


def test_independent_reads_have_no_false_dependency():
    actions=action_dependencies(plan_actions(
        '택배 배송 기능의 완료 조건을 보여주고 기술 스택을 알려줘.'))
    assert [a['depends_on'] for a in actions]==[[],[]]


def test_failed_independent_read_does_not_stop_next_read(tmp_path):
    project,model=ready_project(tmp_path)
    result=project.chat('택배 배송 기능의 완료 조건을 보여주고 기술 스택을 알려줘.')
    assert [a['status'] for a in result['actions']]==['blocked','success']
    assert result['message'].startswith('요청하신 작업 중 일부를 완료했어요.')
    assert 'React' in result['message']
    model.assert_not_called()


def test_failed_mutation_skips_dependent_document_read(tmp_path):
    project,model=ready_project(tmp_path)
    result=project.chat('존재하지 않는 제안을 승인하고 기획서 상태 알려줘')
    assert [a['status'] for a in result['actions']]==['blocked','skipped']
    assert '앞 단계가 완료되지 않아' in result['message']
    assert not project.read().input_requests and not project.read().questions
    model.assert_not_called()


def test_nonexistent_proposal_never_substitutes_or_creates_question(tmp_path):
    project,model=ready_project(tmp_path)
    before=project.read().model_dump()
    result=project.chat('P9999 제안을 승인해 줘')
    assert result['actions'][0]['status']=='blocked'
    after=project.read()
    assert after.model_dump()==before
    assert not after.input_requests and not after.questions
    model.assert_not_called()


def test_document_approval_is_python_only_and_preserves_requirements(tmp_path):
    project,model=ready_project(tmp_path)
    before=project.template.export(project.read())
    result=project.chat('최신 기획서를 최종 승인해 줘')
    assert result['actions'][0]['status']=='success'
    assert result['document']['status']=='approved'
    assert project.template.export(project.read())==before
    model.assert_not_called()


@pytest.mark.parametrize(('title','row','identity_label'),[
    ('데이터 항목',{'name':'신청 일시','purpose':'접수 시각'},'이름: 신청 일시'),
    ('화면 구성',{'screen_or_step':'신청 화면','displayed_information':['상태']},'화면·단계: 신청 화면'),
    ('확정 기술',{'area':'백엔드','choice':'FastAPI'},'기술 영역: 백엔드'),
    ('예외 처리',{'condition':'중복 신청','system_response':'기존 신청 유지'},'조건: 중복 신청'),
])
def test_list_row_identity_is_not_printed_twice(title,row,identity_label):
    message='\n'.join(section_lines(title,[row]))
    assert identity_label not in message
    assert next(value for value in row.values() if isinstance(value,str)) in message


def test_artifact_payload_reports_real_files_and_currentness(tmp_path):
    project,_=ready_project(tmp_path)
    rows=artifact_rows(project,project.read())
    assert [r['type'] for r in rows]==['json','docx','pdf']
    assert all(r['available'] and r['current'] for r in rows)
    assert all(Path(r['path']).is_file() and r['file_uri'].startswith('file:') for r in rows)
    project.output_path.write_text('{}',encoding='utf-8')
    stale=artifact_rows(project,project.read())
    assert stale[0]['current'] and stale[1]['status']=='stale'
    assert stale[1]['available'] and not stale[1]['current']


def test_cli_artifact_paths_include_json_word_pdf_and_status(tmp_path,capsys):
    project,_=ready_project(tmp_path)
    print_artifact_paths(project)
    output=capsys.readouterr().out
    assert '확정 요구사항 JSON' in output
    assert 'Word 기획서' in output and 'PDF 기획서' in output
    assert '최종 승인 대기' in output


def _data_relation_case():
    template,state=incident_state()
    row_id=next(rid for rid,row in state.rows.items() if row.path=='data_rules.fields')
    candidate=SimpleNamespace(state=state.model_copy(deep=True),row_aliases={
        ('data_rules.fields',state.rows[row_id].label):row_id})
    return template,state,candidate,row_id


def test_reviewed_missing_relation_gets_narrow_addition_scope():
    template,state,candidate,row_id=_data_relation_case()
    path='data_rules.fields.related_features'
    targets=reviewed_relation_repair_targets(
        [f'turn_semantic:missing relation {path}@{row_id}:FEAT-007'],
        template,state,candidate,candidate.row_aliases)
    assert (path,row_id) in targets
    assert all(target[0]==path for target in targets)


@pytest.mark.parametrize('issue',[
    'turn_semantic:data_rules.fields.purpose@R0001',
    'turn_semantic:data_rules.fields.related_features@R9999',
    'turn_semantic:related_features somewhere',
])
def test_unreviewed_or_unknown_repair_target_stays_blocked(issue):
    template,state,candidate,_=_data_relation_case()
    assert reviewed_relation_repair_targets([issue],template,state,candidate,candidate.row_aliases)==set()


def test_scoped_relation_addition_is_accepted_but_unrelated_write_is_not():
    _,state,_,row_id=_data_relation_case()
    path='data_rules.fields.related_features'
    quote='신청 일시는 신규 접수 기능에서도 기록한다.'
    plan=TurnPlan(intent='requirements',operations=[])
    relation=TurnOperation(action='extend',path=path,item=row_id,
        value=['FEAT-007'],quotes=[quote])
    repaired,issues=patch_turn_plan(plan,TurnRepair(additions=[relation]),quote,
        {(path,row_id)},{(path,row_id):state.cells[f'{path}@{row_id}'].value})
    assert not issues and repaired.operations==[relation]
    unrelated=relation.model_copy(update={'path':'data_rules.fields.purpose'})
    repaired,issues=patch_turn_plan(plan,TurnRepair(additions=[unrelated]),quote,
        {(path,row_id)},{(path,row_id):state.cells[f'{path}@{row_id}'].value})
    assert repaired is None and issues==['turn_repair_unrelated_addition']


def test_document_status_stale_artifacts_are_not_marked_current(tmp_path):
    project,_=ready_project(tmp_path)
    project.output_path.write_bytes(project.output_path.read_bytes()+b'\n')
    assert document_status(project.output_path)['status']=='stale'
    rows=artifact_rows(project,project.read())
    assert all(not r['current'] for r in rows if r['type'] in ('docx','pdf'))
