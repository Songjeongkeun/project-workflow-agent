# 공식 양식의 결정적 파싱, 근거 좌표, 안전한 후보 및 구형 처리 호환성.
from dataclasses import replace
from pathlib import Path
import re

import pytest

from core.planning_logic import Source
from core.planning_schema import FEATURE_LINK_PATHS, ProjectState, SYSTEM_OWNED_PATHS, Template
from extraction.structured_candidate import inspect_candidate
from storage.file_reader import read_document
from storage.initial_parser import parse_initial_document, parse_initial_text, validate_mapping
from storage.template_validator import (TemplateFormatError, feature_completion_blocks,
                                        inline_initial_fields, scan_template, validate_template)

ROOT = Path(__file__).resolve().parents[1]
FORM = ROOT / 'templates/planning_initial_input.txt'
EXAMPLES = ROOT / 'examples'


@pytest.fixture
def template():
    return Template(ROOT / 'templates/planning-template.json')


@pytest.fixture
def form():
    return FORM.read_text(encoding='utf-8-sig')


def by_path(parsed, path):
    return [slot for slot in parsed.slots if slot.path == path]


def one(parsed, path):
    slot, = by_path(parsed, path)
    return slot


@pytest.mark.parametrize('name,count,features,criteria', [
    ('01-equipment-reservation.txt', 152, 5, 10),
    ('02-inspection-issue-tracker.txt', 141, 3, 6),
    ('03-archive-delivery-request.txt', 130, 3, 6),
    ('04-training-material-review.txt', 127, 3, 6),
    ('04_internal_facility_repair_verified.txt', 211, 7, 14),
    ('05-lost-property-report.txt', 120, 3, 6),
    ('05-office-supply-request-demo.txt', 152, 7, 14),
])
def test_official_examples_end_to_end(name, count, features, criteria, template):
    document = read_document(str(EXAMPLES / name))
    parsed = parse_initial_document(document, template)
    assert len(parsed.slots) == count
    assert {s.path for s in parsed.slots} == set(template.fields) - SYSTEM_OWNED_PATHS
    assert len(by_path(parsed, 'release_scope.features.name')) == features
    done = by_path(parsed, 'release_scope.features.done_criteria')
    assert sum(len(s.value) for s in done) == criteria
    # 비교용 기존 추출 함수와 일치. 반복 행 키는 실제 기능 이름과 분리되어 있다.
    legacy = feature_completion_blocks(document.text)
    assert {name.value: list(next(s.value for s in done if s.row_key == name.row_key))
            for name in by_path(parsed, 'release_scope.features.name')} == legacy
    assert len({(s.path, s.row_key) for s in parsed.slots}) == count
    for slot in parsed.slots:
        assert slot.raw == parsed.source[slot.field.value_start:slot.field.end]
        assert slot.raw.strip() == parsed.source[slot.start:slot.end]
        assert slot.field.start <= slot.field.value_start <= slot.start <= slot.end <= slot.field.end
    # 모든 값의 위치와 전후 경계 확인. 문서 전체에 등장하는 공백 없는 줄은 제목, 섹션 또는 하나의 필드에 속한다.
    spans = [(s.field.start, s.field.end) for s in parsed.slots]
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))
    offset = 0
    for line in parsed.source.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and stripped != '요구사항 명세서' and not re.fullmatch(r'\[[^\]]+\]', stripped):
            assert sum(a <= offset < b for a, b in spans) == 1
        offset += len(line)
    draft = parsed.draft()
    assert not {f.path for f in draft.fields} & SYSTEM_OWNED_PATHS
    base = ProjectState()
    before = base.model_dump()
    trial, report = inspect_candidate(template, base, draft, Source(parsed.source), 0, len(parsed.source))
    assert not report.problems, report.issues
    assert base.model_dump() == before
    exported = template.export(trial.state)
    assert len(exported['release_scope']['features']) == features
    assert all(f['id'] for f in exported['release_scope']['features'])
    assert sum(len(f['done_criteria']) for f in exported['release_scope']['features']) == criteria
    for path in FEATURE_LINK_PATHS:
        for s in by_path(parsed, path):
            if s.status == 'literal':
                assert s.feature_keys
                assert all(key in {n.row_key for n in by_path(parsed, 'release_scope.features.name')} for key in s.feature_keys)


@pytest.mark.parametrize('name', ['ex_01.txt', 'ex_02.txt'])
def test_nonofficial_examples_are_not_silently_parsed(name, template):
    with pytest.raises(TemplateFormatError):
        parse_initial_document(read_document(str(EXAMPLES / name)), template)


def test_schema_mapping_and_empty_form(form, template):
    validate_mapping(template)
    parsed = parse_initial_text(form, template)
    assert len(parsed.slots) == 64
    assert all(s.status == 'blank' for s in parsed.slots)
    assert parsed.draft().fields == []
    assert parsed.pending == ()


def test_schema_drift_fails_closed(form, template):
    template.fields.pop('overview.project_name')
    with pytest.raises(ValueError, match='매핑'):
        parse_initial_text(form, template)


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'utf-16', 'utf-32', 'cp949'])
@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_original_character_offsets_and_encodings(tmp_path, form, template, encoding, newline):
    text = '\n  ' + form.replace('프로젝트명:', '프로젝트명: 프로젝트 A').replace('팀명:', '팀명: 같은 값').replace('요약:', '요약: 같은 값') + '\n\t'
    text = text.replace('\n', newline)
    path = tmp_path / 'form.txt'
    path.write_bytes(text.encode(encoding))
    document = read_document(str(path))
    parsed = parse_initial_document(document, template)
    assert parsed.source == text
    team = one(parsed, 'overview.team_name')
    summary = one(parsed, 'overview.summary')
    assert team.value == summary.value == '같은 값'
    assert team.start < summary.start
    assert parsed.source[summary.start:summary.end] == '같은 값'
    assert summary.start == text.index('같은 값', team.end)
    assert document.evidence_offset == len(text) - len(text.lstrip())


def test_multiline_body_and_embedded_label(form, template):
    text = form.replace('요약:', '요약: 첫 줄: 내용\n  팀명: 본문의 일부\n\n  마지막 줄')
    parsed = parse_initial_text(text, template)
    summary = one(parsed, 'overview.summary')
    assert summary.value == '첫 줄: 내용\n  팀명: 본문의 일부\n\n  마지막 줄'
    assert one(parsed, 'overview.team_name').status == 'blank'
    assert summary.raw.strip() == summary.value


@pytest.mark.parametrize('transform', [
    lambda s: s.replace('요구사항 명세서', '다른 제목', 1),
    lambda s: s.replace('[개요]', '[09 다른 섹션]', 1),
    lambda s: s.replace('프로젝트명:', '새 항목:', 1),
    lambda s: s.replace('프로젝트명:', '프로젝트명:\n프로젝트명:', 1),
    lambda s: s.replace('프로젝트명:', '팀명:', 1),
    lambda s: s.replace('프로젝트명:', '프로젝트명: \x00', 1),
    lambda s: s.replace('[01 대상 사용자 및 문제]', '[02 목표 및 성공 지표]', 1),
])
def test_invalid_forms_consistently_rejected(form, template, transform):
    text = transform(form)
    with pytest.raises(TemplateFormatError):
        validate_template(text)
    with pytest.raises(TemplateFormatError):
        parse_initial_text(text, template)
    assert feature_completion_blocks(text) == {}
    assert inline_initial_fields(text) == {}


@pytest.mark.parametrize('value,expected,status', [('포함', True, 'literal'), ('미포함', False, 'literal'),
    ('제외', False, 'literal'), ('포함 예정', None, 'review'), ('미정', None, 'undecided')])
def test_release_boolean_exact_only(form, template, value, expected, status):
    parsed = parse_initial_text(form.replace('기능명:', '기능명: 기능 A').replace('출시 포함:', '출시 포함: '+value), template)
    slot = one(parsed, 'release_scope.features.included_in_release')
    assert slot.status == status and slot.value is expected


@pytest.mark.parametrize('value,expected,status', [('필수', True, 'literal'), ('선택 사항', False, 'literal'),
    ('필수 아님', False, 'literal'), ('완료 시 필수', None, 'review'), ('미정', None, 'undecided')])
def test_required_boolean_exact_only(form, template, value, expected, status):
    parsed = parse_initial_text(form.replace('데이터 항목:', '데이터 항목: 결과').replace('필수 여부:', '필수 여부: '+value), template)
    slot = one(parsed, 'data_rules.fields.required')
    assert slot.status == status and slot.value is expected
    assert slot.raw.strip() == value


@pytest.mark.parametrize('value,status', [('2026-12-10', 'literal'), ('2026-02-30', 'review'), ('다음 주', 'review'), ('2026-1-2', 'review')])
def test_date_no_guessing(form, template, value, status):
    parsed = parse_initial_text(form.replace('작성일:', '작성일: '+value), template)
    assert one(parsed, 'overview.written_on').status == status


def test_absence_blank_and_undecided_are_distinct(form, template):
    text = form.replace('디자인 링크:', '디자인 링크: 없음').replace('팀원:', '팀원: 미정')
    parsed = parse_initial_text(text, template)
    assert one(parsed, 'overview.team_members').status == 'undecided'
    assert one(parsed, 'release_scope.out_of_scope').status == 'blank'
    links = one(parsed, 'user_experience.design_links')
    assert links.status == 'absent' and links.value == ()
    field, = [f for f in parsed.draft().fields if f.path == links.path]
    assert field.value == [] and field.quotes == ['없음']


def test_mixed_policy_and_unknown_tech_choice_remain_in_source(form, template):
    text = form.replace('추가 고려 사항:', '추가 고려 사항: 모든 시각은 UTC로 기록한다. 제공 방식은 미정이다.').replace('기술 영역:', '기술 영역: 인증·인가')
    parsed = parse_initial_text(text, template)
    policy = one(parsed, 'policies.open_considerations')
    area = one(parsed, 'release_scope.tech_stack.area')
    assert policy.status == area.status == 'review'
    assert 'UTC' in policy.raw and area.raw.strip() == '인증·인가'
    assert one(parsed, 'release_scope.tech_stack.choice').status == 'blank'
    assert not any(f.path.startswith('release_scope.tech_stack.') for f in parsed.draft().fields)


@pytest.mark.parametrize('value,status,expected', [
    ('PC 웹, 태블릿 웹', 'literal', ('PC 웹', '태블릿 웹')),
    ('PC 웹(내부망, 외부망), 모바일 웹', 'literal', ('PC 웹(내부망, 외부망)', '모바일 웹')),
    ('PC 웹,', 'review', None), ('PC 웹 또는 모바일 웹', 'review', None),
    ('PC 웹, PC 웹', 'review', None), ('PC 웹(내부망, 모바일 웹', 'review', None),
    ('PC 웹, 모바일 웹은 추후 지원한다.', 'review', None),
])
def test_enumeration_is_conservative(form, template, value, status, expected):
    parsed = parse_initial_text(form.replace('지원 플랫폼:', '지원 플랫폼: '+value), template)
    s = one(parsed, 'release_scope.supported_platforms')
    assert s.value == expected and s.status == status
    assert s.raw.strip() == value


def test_free_text_with_commas_not_split(form, template):
    text = form.replace('출시 전 확인:', '출시 전 확인: 정상 요청, 실패 요청을 각각 확인한다.')
    s = one(parse_initial_text(text, template), 'release_plan.pre_launch_checks')
    assert s.value == ('정상 요청, 실패 요청을 각각 확인한다.',)


def test_duplicate_identity_does_not_merge(form, template):
    text = form.replace('기능명:', '기능명: 같은 기능', 1)
    start, end = text.index('기능명:'), text.index('제외할 범위:')
    block = text[start:end]
    text = text[:end] + block.replace('같은 기능', '같은기능') + text[end:]
    parsed = parse_initial_text(text, template)
    names = by_path(parsed, 'release_scope.features.name')
    assert len(names) == 2 and names[0].row_key != names[1].row_key
    assert all(s.status == 'review' for s in names)
    assert not any(f.path.startswith('release_scope.features.') for f in parsed.draft().fields)


@pytest.mark.parametrize('related,expected', [('기능 A', True), ('기능 A, 존재하지 않음', False), ('기능', False), ('FEAT-001', False)])
def test_reference_is_exact_and_all_or_nothing(form, template, related, expected):
    text = form.replace('기능명:', '기능명: 기능 A').replace('화면:', '화면: 화면 A', 1).replace('관련 기능:', '관련 기능: '+related, 1)
    parsed = parse_initial_text(text, template)
    s = one(parsed, 'user_experience.screens.related_features')
    assert bool(s.feature_keys) is expected
    assert s.status == ('literal' if expected else 'review')
    if expected:
        assert s.feature_keys == (one(parsed, 'release_scope.features.name').row_key,)


@pytest.mark.parametrize('criteria,status', [('완료 기준:\n- 하나\n- 둘', 'literal'), ('완료 기준: 단일 기준', 'literal'),
    ('완료 기준:\n- 하나\n- 하나', 'review'), ('완료 기준: 단일 기준\n- 추가', 'review'), ('완료 기준:\n- 하나\n- ', 'review')])
def test_completion_format_and_no_silent_dedup(form, template, criteria, status):
    text = form.replace('기능명:', '기능명: 기능 A').replace('완료 기준:\n- \n- ', criteria)
    s = one(parse_initial_text(text, template), 'release_scope.features.done_criteria')
    assert s.status == status
    assert s.raw.strip() == criteria.split(':', 1)[1].strip()


def test_legacy_helpers_multiline_behavior(form, template):
    text = form.replace('기능명:', '기능명: 기능 A').replace('완료 기준:\n- \n- ', '완료 기준:\n- 하나\n- 둘').replace('지원 플랫폼:', '지원 플랫폼: PC 웹\n  이어지는 본문')
    assert feature_completion_blocks(text) == {'기능 A': ['하나', '둘']}
    assert '지원 플랫폼' not in inline_initial_fields(text)
    assert one(parse_initial_text(text, template), 'release_scope.supported_platforms').status == 'review'


def test_document_tampering_rejected(tmp_path, form, template):
    path = tmp_path / 'form.txt'
    path.write_text(form, encoding='utf-8')
    document = read_document(str(path))
    with pytest.raises(TemplateFormatError):
        parse_initial_document(replace(document, text=document.text + '위조'), template)
