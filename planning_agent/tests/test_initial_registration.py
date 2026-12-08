"""Official TXT registration policy and existing LLM extraction regression."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from main import Project
from planning_agent import build_processor
from core.planning_schema import ProjectState, Template
from core.planning_logic import Source
from core.model_runtime import RecoveryBudget, ModelError
from extraction.structured_initial import ingest_initial, StructuredDraft, StructuredField, StructuredVerdict
from storage.file_reader import read_document
from storage.template_validator import validate_initial_document, validate_template, TemplateFormatError

ROOT = Path(__file__).resolve().parents[1]
FORM = ROOT / 'templates/planning_initial_input.txt'

@pytest.fixture
def template():
    return Template(ROOT / 'templates/planning-template.json')

@pytest.fixture
def project(tmp_path, template):
    return Project(tmp_path, 'TXT01', template, build_processor(template))


def filled():
    text = FORM.read_text(encoding='utf-8-sig')
    for label, value in [('프로젝트명','공용 물품 대여'), ('요약','물품 대여 관리'), ('대상 사용자','직원'), ('기능명','신청'), ('핵심 동작','직원이 신청한다.'), ('출시 포함','포함'), ('우선순위','P0'), ('데이터 항목','신청 사유'), ('필수 여부','선택')]:
        text = text.replace(label+': ', label+': '+value, 1)
    text = text.replace('완료 기준:\n- \n- ', '완료 기준:\n- 신청을 저장한다.\n- 승인 대기로 등록한다.', 1)
    text = text.replace('제외할 범위:', '기능명: 취소\n핵심 동작: 직원이 취소한다.\n출시 포함: 제외\n우선순위: P1\n완료 기준:\n- 취소 결과를 표시한다.\n\n제외할 범위:', 1)
    text = text.replace('필수 여부: 선택\n관련 기능: ', '필수 여부: 선택\n관련 기능: 신청, 취소', 1)
    return text


def upload(tmp_path, text, encoding='utf-8'):
    path = tmp_path / '작성본.txt'
    path.write_bytes(text.encode(encoding))
    return read_document(str(path))


def test_official_form_validation_only():
    assert validate_initial_document(read_document(str(FORM))) is None
    assert validate_template(filled()) is None


def model_draft():
    """Scripted model response, never used by production extraction."""
    def field(path,value,quote,key=None):
        return StructuredField(path=path,local_key=key,value=value,quotes=[quote])
    F='release_scope.features.'
    D='data_rules.fields.'
    return StructuredDraft(fields=[
        field('overview.project_name','공용 물품 대여','프로젝트명: 공용 물품 대여'),
        field('overview.summary','물품 대여 관리','요약: 물품 대여 관리'),
        field('user_problem.target_users','직원','대상 사용자: 직원'),
        field(F+'name','신청','기능명: 신청','apply'),
        field(F+'behavior_and_value','직원이 신청한다.','핵심 동작: 직원이 신청한다.','apply'),
        field(F+'included_in_release',True,'출시 포함: 포함','apply'),
        field(F+'priority','P0','우선순위: P0','apply'),
        StructuredField(path=F+'done_criteria',local_key='apply',value=['신청을 저장한다.','승인 대기로 등록한다.'],quotes=['신청을 저장한다.','승인 대기로 등록한다.']),
        field(F+'name','취소','기능명: 취소','cancel'),
        field(F+'behavior_and_value','직원이 취소한다.','핵심 동작: 직원이 취소한다.','cancel'),
        field(F+'included_in_release',False,'출시 포함: 제외','cancel'),
        field(F+'priority','P1','우선순위: P1','cancel'),
        field(F+'done_criteria',['취소 결과를 표시한다.'],'취소 결과를 표시한다.','cancel'),
        field(D+'name','신청 사유','데이터 항목: 신청 사유','reason'),
        field(D+'required',False,'필수 여부: 선택','reason'),
        StructuredField(path=D+'related_features',local_key='reason',feature_keys=['apply','cancel'],quotes=['관련 기능: 신청, 취소']),
    ])


def test_existing_extraction_boolean_links_and_evidence(template):
    text = filled().strip()
    calls=[]
    reviews=[]
    def extract(payload):
        calls.append(payload)
        return model_draft()
    def review(payload):
        reviews.append(payload)
        return StructuredVerdict(valid=True,issues=[])
    def forbidden(*args,**kwargs):
        raise AssertionError('valid model response must not be repaired')
    processor=SimpleNamespace(template=template,fields=template.fields,model=SimpleNamespace(structured_extract=extract,structured_correct=forbidden,structured_review=review))
    result=ingest_initial(processor,ProjectState(),text,'form.txt',budget=RecoveryBudget(4))
    assert result.source_review_verified
    assert len(calls)==1 and calls[0]['source_text']==text
    assert reviews
    out = template.export(result.state)
    features = out['release_scope']['features']
    assert [f['name'] for f in features] == ['신청','취소']
    assert [f['included_in_release'] for f in features] == [True,False]
    assert features[0]['done_criteria'] == ['신청을 저장한다.','승인 대기로 등록한다.']
    data = out['data_rules']['fields'][0]
    assert data['required'] is False
    assert set(data['related_features']) == {f['id'] for f in features}
    for cell in result.state.cells.values():
        for e in cell.evidence:
            assert text[e.start:e.end] == e.quote

@pytest.mark.parametrize('encoding',['utf-8','utf-8-sig','cp949','utf-16'])
def test_encoding(tmp_path,encoding):
    assert validate_initial_document(upload(tmp_path, '\n'+filled().replace('\n','\r\n'),encoding)) is None

@pytest.mark.parametrize('old,new',[('요구사항 명세서','다른 문서'),('[개요]','[다른 섹션]'),('팀명: ','다른 항목: '),('팀명: ','팀명: \n팀명: '),('프로젝트 유형: ','')])
def test_invalid_form_no_registration(project,tmp_path,old,new):
    doc=upload(tmp_path, FORM.read_text(encoding='utf-8-sig').replace(old,new,1))
    with patch.object(project,'_run_turn',side_effect=AssertionError('model path invoked')):
        assert '실패' in project.turn(doc)
    assert project.read().initial_input_status=='not_received'
    assert not project.input_path.exists()

@pytest.mark.parametrize('name',[None,'fake.txt'])
def test_initial_text_blocked(project,name):
    with patch.object(project,'_run_turn',side_effect=AssertionError('model path invoked')):
        assert 'TXT' in project.turn(filled(),name=name)
    assert not project.input_path.exists()
    assert project.read().initial_input_status=='not_received'


def test_blank_registration_persists_before_model(project):
    doc=read_document(str(FORM))
    with patch.object(project,'_run_turn',side_effect=AssertionError('model path invoked')):
        doc_id=project.register_initial_document(doc)
    state=project.read()
    assert doc_id=='DOC-000001'
    assert state.initial_input_status=='accepted'
    assert state.initial_analysis_status=='pending'
    assert project._registered_document(state).raw==doc.raw
    assert len(project.input_path.read_text(encoding='utf-8').splitlines())==1


def test_registration_rollback(project):
    import main
    original=main.atomic_write
    def fail(path,text):
        if path==project.state_path:
            raise OSError('disk full')
        return original(path,text)
    with patch('main.atomic_write',side_effect=fail):
        with pytest.raises(ValueError):
            project.register_initial_document(read_document(str(FORM)))
    assert project.read().initial_input_status=='not_received'
    assert not project.input_path.exists()
    assert not list(project.source_dir.glob('*.txt'))
    assert not project.journal_path.exists()


def test_analysis_failure_keeps_registration_and_retry(project,tmp_path):
    doc=upload(tmp_path,filled())
    def fail(*args,**kwargs):
        s=project.read()
        assert s.initial_input_status=='accepted' and s.initial_analysis_status=='pending'
        assert project._registered_document(s).raw==doc.raw
        raise ModelError('simulated API failure',kind='request_rejected')
    with patch.object(project,'_run_turn',side_effect=fail) as call:
        response=project.chat(doc)
        assert response['chat_enabled'] is True
        assert response['initial_registration']['status']=='accepted'
        assert response['initial_registration']['analysis_status']=='failed'
        assert response['handoff_status']=='verification_failed'
        assert any(r['kind']=='registration' and r['status']=='success' for r in response['actions'])
        assert '아직 반영하지 않았어요' in project.turn('기능을 수정해 줘')
        project.turn('/retry-initial')
        project.turn(doc)
        assert call.call_count==3
    assert len(project.input_path.read_text(encoding='utf-8').splitlines())==1
    assert project.read().initial_document_id=='DOC-000001'


@pytest.mark.parametrize('old,new',[('출시 포함: 포함','출시 포함: 나중에 결정'),('관련 기능: 신청, 취소','관련 기능: 없는 기능'),('요약: 물품 대여 관리','요약: '+'가'*8100)])
def test_ambiguous_or_long_registers_without_semantic_gate(project,tmp_path,old,new):
    doc=upload(tmp_path,filled().replace(old,new,1))
    assert project.register_initial_document(doc)=='DOC-000001'
    assert project._registered_document(project.read()).text==doc.text


def test_multiple_lines_and_indent_preserved(tmp_path):
    text=filled().replace('핵심 동작: 직원이 신청한다.', '핵심 동작: 직원이 신청한다.\n  정책: 조건을 확인한다.\n  관련 기능: 설명 안의 레이블\nhttps://example.com/abc',1)
    doc=upload(tmp_path,text)
    assert validate_initial_document(doc) is None
    assert doc.text==text.strip()


def test_repeat_incomplete_block_is_rejected(tmp_path):
    doc=upload(tmp_path,filled().replace('핵심 동작: 직원이 취소한다.\n','',1))
    with pytest.raises(TemplateFormatError):
        validate_initial_document(doc)


def test_no_semantic_extraction_before_registration(project,tmp_path):
    doc=upload(tmp_path,filled())
    with patch.object(project.processor.model,'structured_extract',side_effect=AssertionError('LLM invoked')) as extract:
        assert project.register_initial_document(doc)=='DOC-000001'
        extract.assert_not_called()


def test_registration_survives_model_failure_in_existing_ingestion(project,tmp_path,monkeypatch):
    import sys
    doc=upload(tmp_path,filled())
    def invoke(processor,state,text,**kw):
        assert text==doc.text
        assert kw['initial_analysis']
        assert project.read().initial_input_status=='accepted'
        def fail(payload):
            assert payload['source_text']==doc.text
            raise ModelError('simulated model error',kind='request_rejected')
        scripted=SimpleNamespace(template=processor.template,fields=processor.fields,model=SimpleNamespace(structured_extract=fail))
        return ingest_initial(scripted,state,text,kw['source_name'])
    monkeypatch.setitem(sys.modules,'planning_graph',SimpleNamespace(invoke_managed_graph=invoke))
    response=project.chat(doc)
    assert response['chat_enabled'] is True
    assert response['initial_registration']['analysis_status']=='failed'
    assert project._registered_document(project.read()).raw==doc.raw
    assert len(project.input_path.read_text(encoding='utf-8').splitlines())==1


def test_successful_analysis_persistence_and_chat_route(project,tmp_path,monkeypatch):
    """Simulate the graph boundary and model responses; use real extraction/validation/storage."""
    import sys
    doc=upload(tmp_path,filled())
    def invoke(processor,state,text,**kw):
        assert kw['initial_analysis'] and state.initial_input_status=='accepted'
        assert state.initial_analysis_status=='pending'
        assert text==doc.text
        assert 'initial_draft' not in kw
        def extract(payload):
            assert payload['source_text']==doc.text
            return model_draft()
        def no_repair(*args,**kwargs):
            raise AssertionError('valid model response must not be repaired')
        scripted=SimpleNamespace(template=processor.template,fields=processor.fields,
            model=SimpleNamespace(structured_extract=extract,structured_correct=no_repair,
                structured_review=lambda payload: StructuredVerdict(valid=True,issues=[])))
        result=ingest_initial(scripted,state,text,kw['source_name'],budget=RecoveryBudget(4))
        kw['persist_action'](result,text,state,True)
        return '분석 완료'
    monkeypatch.setitem(sys.modules,'planning_graph',SimpleNamespace(invoke_managed_graph=invoke,is_proposal_request=lambda _:False))
    response=project.chat(doc)
    assert response['initial_registration']['analysis_status']=='completed', response['message']
    assert response['chat_enabled'] is True
    assert project.template.export(project.read())['release_scope']['features'][0]['name']=='신청'
    assert len(project.input_path.read_text(encoding='utf-8').splitlines())==1
    with patch.object(project,'_run_turn',return_value='기존 챗봇 실행') as call:
        assert project.turn('보관 정책을 수정해 줘')=='기존 챗봇 실행'
        call.assert_called_once()
        assert '이미 등록' in project.turn(doc)
    assert len(project.input_path.read_text(encoding='utf-8').splitlines())==1
