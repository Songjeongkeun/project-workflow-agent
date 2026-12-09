from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from docx import Document

from core.planning_logic import Source
from core.planning_schema import ProjectState, Template
from core.rule_catalog import pack_requirements, expand_requirements
from document.planning_word import render_planning_docx
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft, StructuredField
from providers.common.extractor import CommonExtractor
from providers.gemini.adapter import GeminiIndependentExtractor


TEMPLATE = Path(__file__).resolve().parents[1] / 'templates/planning-template.json'
OPEN = 'policies.open_considerations'
DATA = 'data_rules.fields'
VALIDATION = 'data_rules.input_validation'


def test_gemini_candidate_preserves_exact_source_and_exports_conditional_requiredness():
    template = Template(TEMPLATE)
    source = (
        '연동: 조직 계정 로그인. 구체적인 계정 연동 방식은 미정이다.\n'
        '방문 일시는 미래 일시여야 한다.\n'
        '참석 등록 마감은 미정이다.\n'
        '[데이터]\n데이터 항목: 방문 사유\n필수 여부: 외부 방문 시 필수\n'
        '데이터 항목: 접수번호\n필수 여부: 필수\n'
    )
    draft = StructuredDraft(fields=[
        StructuredField(path='release_scope.service_components_and_integrations',
                        value='조직 계정 로그인.', quotes=['조직 계정 로그인.']),
        StructuredField(path=OPEN, value=['참석 등록 마감은 미정이다.'],
                        quotes=['참석 등록 마감은 미정이다.']),
        StructuredField(path=VALIDATION, value='방문 일시는 미래 일시여야 한다.',
                        quotes=['방문 일시는 미래 일시여야 한다.']),
        StructuredField(path=f'{DATA}.name', local_key='visit', value='방문 사유', quotes=['방문 사유']),
        StructuredField(path=f'{DATA}.required', local_key='visit', value=True, quotes=['외부 방문 시 필수']),
        StructuredField(path=f'{DATA}.name', local_key='number', value='접수번호', quotes=['접수번호']),
        StructuredField(path=f'{DATA}.required', local_key='number', value=True,
                        quotes=['데이터 항목: 접수번호\n필수 여부: 필수']),
    ])
    model = GeminiIndependentExtractor()
    payload = {'source_text': source, 'fields': template.fields}
    with patch.object(CommonExtractor, 'structured_extract', return_value=draft):
        candidate = model.structured_extract(payload)
    result, report = inspect_candidate(template, ProjectState(), candidate, Source(text=source), 0, len(source))
    assert not report.issues
    document = template.export(result.state)
    assert document['policies']['open_considerations'] == [
        '참석 등록 마감은 미정이다.', '구체적인 계정 연동 방식은 미정이다.',
    ]
    rows = {row['name']: row for row in document['data_rules']['fields']}
    assert rows['방문 사유']['required'] is None
    assert rows['접수번호']['required'] is True
    assert all('required_when' not in row for row in rows.values())
    assert document['data_rules']['input_validation'].splitlines() == [
        '방문 일시는 미래 일시여야 한다.', '외부 방문 시 방문 사유 항목 필수',
    ]
    assert expand_requirements(pack_requirements(document)) == document
    word = Document(BytesIO(render_planning_docx(document)))
    assert any('구체적인 계정 연동 방식은 미정이다.' in p.text for p in word.paragraphs)
    assert any('외부 방문 시 방문 사유 항목 필수' in p.text for p in word.paragraphs)


@pytest.mark.parametrize('source', [
    '네트워크가 연결되면 인증 방식은 미정이다.',
    '인증 방식은 미정이다?',
    '인증 방식은 미정이 아니다.',
    '예시: 인증 방식은 미정이다.',
    '[데이터]\n데이터 항목: 사유\n필수 여부: 입력 시 필수\n데이터 항목: 사유\n필수 여부: 선택',
    '[데이터]\n데이터 항목: 사유\n필수 여부: 입력 시 필수\n필수 여부: 선택',
])
def test_ambiguous_or_compound_text_is_left_to_independent_review(source):
    draft = StructuredDraft(fields=[
        StructuredField(path=f'{DATA}.name', local_key='reason', value='사유', quotes=['사유'])
    ])
    model = GeminiIndependentExtractor()
    payload = {'source_text': source, 'fields': {OPEN: 'list', VALIDATION: 'text', f'{DATA}.required': 'bool'}}
    with patch.object(CommonExtractor, 'structured_extract', return_value=draft):
        assert model.structured_extract(payload) is draft


def test_does_not_duplicate_declared_status_or_cross_extraction_partition():
    source = '연동: 조직 계정 로그인. 인증 방식은 미정이다.'
    existing = StructuredField(path='release_scope.service_components_and_integrations',
                               value='조직 계정 로그인. 인증 방식은 미정입니다.', quotes=['인증 방식은 미정이다.'])
    model = GeminiIndependentExtractor()
    draft = StructuredDraft(fields=[existing])
    with patch.object(CommonExtractor, 'structured_extract', return_value=draft):
        for fields in ({OPEN: 'list'}, {VALIDATION: 'text'}):
            assert model.structured_extract({'source_text': source, 'fields': fields}) is draft


def test_new_explicit_rules_append_to_previous_source_window():
    source = '회원 인증 방식은 미정이다.\n데이터 항목: 사유\n필수 여부: 반려 시 필수'
    draft = StructuredDraft(fields=[
        StructuredField(path=f'{DATA}.name', local_key='reason', value='사유', quotes=['사유'])
    ])
    model = GeminiIndependentExtractor()
    payload = {'source_text': source,
               'fields': {OPEN: 'list', VALIDATION: 'text', f'{DATA}.required': 'bool'},
               'existing': {
                   'policies': {'open_considerations': ['서비스 출시일은 미정이다.']},
                   'data_rules': {'input_validation': '날짜는 미래여야 한다.'}}}
    with patch.object(CommonExtractor, 'structured_extract', return_value=draft):
        candidate = model.structured_extract(payload)
    fields = {field.path: field for field in candidate.fields}
    assert fields[OPEN].mode == fields[VALIDATION].mode == 'append'
