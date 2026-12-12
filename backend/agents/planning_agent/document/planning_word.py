# 요구사항 JSON을 기획서 양식의 Word로 작성하고 LibreOffice를 이용해 PDF로 변환한다.


from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor

# 기획서 본문의 챕터 순서와 챕터마다 표시할 JSON 필드를 정한 설정
# 원본 8페이지 PDF의 목차, 하위 항목 순서 유지
SECTIONS = (
    ("user_problem", "01 대상 사용자 및 문제", (
        ("대상 사용자", ("target_users",)),
        ("이용 상황", ("usage_context",)),
        ("현재 방식", ("current_method",)),
        ("문제점", ("pain_points",)),
        ("문제의 근거", ("evidence",)),
    )),
    ("goals", "02 목표 및 성공 지표", (
        ("기대하는 변화", ("expected_change",)),
        ("성공 지표", ("metrics",)),
    )),
    ("release_scope", "03 주요 기능 및 출시 범위", (
        ("핵심 기능과 우선순위", ("features",)),
        ("기능별 완료 기준", ("done_criteria",)),
        ("이번 출시에서 제외할 범위", ("out_of_scope",)),
        ("지원 플랫폼", ("supported_platforms",)),
        ("사용 기술 및 선택 근거", ("tech_stack",)),
        ("서비스 구성 요소 및 외부 연동", ("service_components_and_integrations",)),
        ("접근·설치 및 실행", ("access_install_and_run",)),
    )),
    ("user_experience", "04 사용자 흐름 및 화면 구성", (
        ("사용 흐름도", ("flow",)),
        ("주요 화면 및 입력 방식", ("screens",)),
        ("화면 설계 참고 링크", ("design_links",)),
    )),
    ("policies", "05 기능 정책 및 예외 처리", (
        ("이용 조건 및 권한", ("eligibility_and_permissions",)),
        ("동작 규칙 및 상태 변화", ("behavior_and_state_changes",)),
        ("예외 상황 및 대응", ("exceptions",)),
        ("추가 고려 사항", ("open_considerations",)),
    )),
    ("data_rules", "06 데이터 요소 및 처리 규칙", (
        ("데이터 항목 및 구조", ("fields",)),
        ("저장 및 관리 규칙", ("storage_and_management",)),
        ("입력·검증 규칙", ("input_validation",)),
        ("오류 및 데이터 무결성 처리", ("error_and_integrity_handling",)),
    )),
    ("release_plan", "07 출시 계획 및 검증", (
        ("일정 및 담당", ("milestones",)),
        ("출시 전 확인", ("pre_launch_checks",)),
        ("출시 후 확인", ("post_launch_checks",)),
        ("용어 및 참고 자료", ("glossary_and_references",)),
    )),
)

# 표로 표현할 항목마다 열 제목, JSON 키, 열 너비를 정의함. 
TABLES = {
    "metrics": (
        ("지표", ("name",), 36), ("현재값", ("current_value",), 22),
        ("목표값", ("target_value",), 22), ("측정 방법", ("measurement_method",), 52),
        ("확인 시점", ("measurement_timing",), 38),
    ),
    "features": (
        ("기능 ID", ("id",), 22), ("기능명", ("name",), 31),
        ("핵심 동작 / 제공 가치", ("behavior_and_value",), 73),
        ("우선순위", ("priority",), 22), ("출시 포함", ("included_in_release",), 22),
    ),
    "done_criteria": (
        ("기능 ID", ("id",), 35), ("완료 기준", ("done_criteria",), 135),
    ),
    "tech_stack": (
        ("기술 영역", ("area",), 35), ("사용 기술", ("choice",), 37),
        ("선택 이유", ("reason",), 64), ("출처", ("origin",), 34),
    ),
    "screens": (
        ("화면 ID / 화면·단계", ("id", "screen_or_step"), 37),
        ("표시 정보", ("displayed_information",), 32),
        ("입력 항목", ("input_fields",), 30),
        ("사용자 행동", ("user_action",), 26),
        ("다음 화면", ("next_screen",), 22),
        ("관련 기능 ID", ("related_features",), 23),
    ),
    "exceptions": (
        ("발생 상황 / 조건", ("condition",), 39),
        ("시스템 처리", ("system_response",), 40),
        ("사용자 안내", ("user_guidance",), 36),
        ("복구 방법", ("recovery",), 32),
        ("관련 기능 ID", ("related_features",), 23),
    ),
    "fields": (
        ("데이터 항목", ("name",), 29), ("용도", ("purpose",), 33),
        ("출처", ("source",), 29), ("형식·구조", ("format_and_structure",), 39),
        ("필수 여부", ("required",), 19), ("관련 기능 ID", ("related_features",), 21),
    ),
    "milestones": (
        ("단계", ("stage",), 27), ("일정", ("schedule",), 29),
        ("담당", ("owner",), 27), ("산출물", ("deliverable",), 43),
        ("완료 기준", ("completion_criteria",), 44),
    ),
    "glossary_and_references": (
        ("용어 / 자료명", ("name",), 43),
        ("정의", ("definition",), 73), ("참고 링크", ("url",), 54),
    ),
}

# 표지의 각 JSON 필드에 붙일 한국어 제목
COVER = {"project_name": "프로젝트명", "team_name": "팀명", "team_members": "팀원",
         "written_on": "작성일", "summary": "기획 개요 / 요약"}

# 값이 문자열 하나가 아니라 문자열 목록이어야 하는 필드 모음
LIST_FIELDS = {
    "team_members", "evidence", "out_of_scope", "supported_platforms", "input_fields",
    "design_links", "open_considerations", "pre_launch_checks", "post_launch_checks",
    "done_criteria", "related_features",
}

# true/false를 문서에서 보여 줄 한국어 표현으로 바꿀 때 사용
BOOLEAN_LABELS = {"included_in_release": ("포함", "제외"), "required": ("필수", "선택")}
# 여러 필드를 한 표 칸에 합칠 때 어떤 값인지 표시할 짧은 제목
PART_LABELS = {"id": "ID", "screen_or_step": "화면", "related_features": "관련 기능"}
INK = RGBColor(34, 57, 75)
TEAL = RGBColor(29, 108, 112)
MUTED = RGBColor(117, 133, 143)

# 문서화할 수 없는 데이터나 PDF 변환 실패를 호출한 쪽에 알려 줄 전용 예외 종류
# 기획서 입력 검증과 Word·PDF 변환 실패를 나타낸다.
class PlanningDocumentError(ValueError):
    pass

# 입력값이 JSON 객체인지와 허용되지 않은 추가 필드가 있는지 확인
# 문서 입력값이 필요한 구조화 객체인지 검사한다.
def _check_object(record, keys, path):
    if not isinstance(record, Mapping):
        raise PlanningDocumentError(f"{path}: JSON 객체가 필요합니다.")
    unknown = record.keys() - set(keys)
    if unknown:
        names = ", ".join(sorted(map(str, unknown)))
        raise PlanningDocumentError(f"{path}: 지원하지 않는 키 ({names})")

# JSON 필드 하나의 값을 꺼내 문서에 인쇄할 문자열로 바꿈(자료형 확인 후 문자열로 변환)
# 문서에 표시할 필드 값을 읽고 빈 값의 표기를 정리한다.
def _value(record, key, path):
    value = record.get(key)
    if value is None:
        return ""
    if key in BOOLEAN_LABELS:
        if type(value) is not bool:
            raise PlanningDocumentError(f"{path}.{key}: true, false 또는 null이 필요합니다.")
        return BOOLEAN_LABELS[key][0 if value else 1]
    if key in LIST_FIELDS:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise PlanningDocumentError(f"{path}.{key}: 문자열 배열 또는 null이 필요합니다.")
        separator = ", " if key in {"team_members", "input_fields", "related_features"} else "\n"
        return separator.join(item.strip() for item in value if item.strip())
    if not isinstance(value, str):
        raise PlanningDocumentError(f"{path}.{key}: 문자열 또는 null이 필요합니다.")
    return value.strip()

# 여러 JSON 필드를 하나의 문단이나 표 칸으로 합치는 함수(JSON 값 + 라벨 + 줄바꿈)
# 표시할 여러 값을 문서의 한 문자열로 결합한다.
def _combine(record, keys, path):
    parts = []
    for key in keys:
        value = _value(record, key, path)
        if value:
            label = PART_LABELS.get(key) if len(keys) > 1 else None
            parts.append(f"{label}: {value}" if label else value)
    return "\n".join(parts)

#  Word 표의 머리글 배경색을 XML 속성으로 지정
# Word 표 셀의 배경색을 설정한다.
def _shade(cell, color="E8F1F1"):
    fill = OxmlElement("w:shd")
    fill.set(qn("w:fill"), color)
    cell._tc.get_or_add_tcPr().append(fill)

# 표 셀의 테두리 지정
# Word 표 셀의 테두리를 설정한다.
def _set_cell_border(cell):
    tc_pr = cell._tc.get_or_add_tcPr()
    borders = tc_pr.first_child_found_in("w:tcBorders")
    if borders is None:
        borders = OxmlElement("w:tcBorders")
        tc_pr.append(borders)
    for edge in ("top", "left", "bottom", "right"):
        line = OxmlElement(f"w:{edge}")
        line.set(qn("w:val"), "single")
        line.set(qn("w:sz"), "4")
        line.set(qn("w:color"), "D3DEDE")
        borders.append(line)

# Word 문서의 A4 페이지 크기/여백/한글 폰트/제목 스타일 설정
# Word 문서의 용지·여백·기본 글꼴과 스타일을 설정한다.
def _format_document(doc, font_name):
    page = doc.sections[0]
    page.page_width, page.page_height = Mm(210), Mm(297)
    page.left_margin = page.right_margin = Mm(20)
    page.top_margin, page.bottom_margin = Mm(17), Mm(16)
    page.header_distance, page.footer_distance = Mm(7), Mm(9)
    for name, size in (("Normal", 9), ("Title", 20), ("Heading 1", 16), ("Heading 2", 10)):
        style = doc.styles[name]
        style.font.name = font_name
        style.font.size = Pt(size)
        style.font.color.rgb = INK
        fonts = style.element.get_or_add_rPr().rFonts
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fonts.attrib.pop(qn(f"w:{attribute}"), None)
        fonts.set(qn("w:eastAsia"), font_name)
    doc.styles["Normal"].paragraph_format.space_after = Pt(3)
    doc.styles["Heading 1"].paragraph_format.space_before = Pt(10)
    doc.styles["Heading 1"].paragraph_format.space_after = Pt(7)
    doc.styles["Heading 2"].paragraph_format.space_before = Pt(10)
    doc.styles["Heading 2"].paragraph_format.space_after = Pt(4)
    header = page.header.paragraphs[0]
    header.add_run("서비스·기능 기획서").font.color.rgb = INK
    header.style = doc.styles["Normal"]
    footer = page.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    footer.add_run("프로젝트 기획서  |  ").font.color.rgb = MUTED
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)

# JSON의 행 목록을 Word 표로 그림(행/열을 검증 > 표 채우기)
# 기획서 섹션에 맞는 표를 추가하고 제목과 셀 서식을 적용한다.
def _add_table(doc, records, columns, path):
    if records is None:
        records = []
    if not isinstance(records, list):
        raise PlanningDocumentError(f"{path}: 행 객체의 배열 또는 null이 필요합니다.")
    keys = [key for _, fields, _ in columns for key in fields]
    if path.endswith("features") or path.endswith(".features"):
        keys = list(set(keys) | {"id", "name", "behavior_and_value", "priority", "included_in_release", "done_criteria"})
    rows = []
    for index, record in enumerate(records):
        row_path = f"{path}[{index}]"
        _check_object(record, keys, row_path)
        values = [_combine(record, fields, row_path) for _, fields, _ in columns]
        if any(values):
            rows.append(values)

    table = doc.add_table(rows=1, cols=len(columns))
    table.style = "Table Grid"
    table.autofit = False
    table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for column, (_, _, width) in zip(table.columns, columns):
        column.width = Mm(width)
    for index, values in enumerate([[label for label, _, _ in columns], *(rows or [[""] * len(columns)])]):
        row = table.rows[0] if index == 0 else table.add_row()
        for cell, value, (_, _, width) in zip(row.cells, values, columns):
            cell.width = Mm(width)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            _set_cell_border(cell)
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_before = Pt(3)
            paragraph.paragraph_format.space_after = Pt(3)
            paragraph.paragraph_format.keep_together = True
            run = paragraph.add_run(value)
            run.font.size = Pt(7.5 if len(columns) >= 5 else 8.5)
            if index == 0:
                run.bold = True
                _shade(cell)
                paragraph.paragraph_format.keep_with_next = True

# 소제목, 해당 내용(기획 내용)을 일반 문단으로 추가
# 값이 있는 필드를 기획서 본문이나 표에 추가한다.
def _add_field(doc, label, text):
    doc.add_heading(label, level=2)
    paragraph = doc.add_paragraph(text or "—")
    paragraph.paragraph_format.keep_together = True
    paragraph.paragraph_format.space_after = Pt(5)

# 기획서 본문 한 챕터 작성. 소제목별로 문단인지 표인지 선택해 출력(JSON 순서)
# 템플릿 섹션 순서에 맞춰 제목과 세부 내용을 작성한다.
def _add_section(doc, title, records, fields):
    doc.add_heading(title, level=1)
    for label, keys in fields:
        field = keys[0]
        if field == "done_criteria":
            doc.add_heading(label, level=2)
            _add_table(doc, records.get("features", []), TABLES[field], "release_scope.features")
        elif field in TABLES:
            doc.add_heading(label, level=2)
            _add_table(doc, records.get(field, []), TABLES[field], f"{title}.{field}")
        else:
            _add_field(doc, label, _combine(records, keys, title))

# 다음 챕터를 새 페이지에서 시작할 때 페이지 나눔 추가
# 기획서의 다음 장이 새 페이지에서 시작하도록 구분한다.
def _page_break(doc):
    doc.add_page_break()

# 최상위 문서 생성 함수(전체 JSON 검증 → Word 생성 → 표지 → 본문 → DOCX 바이트 반환)
# 요구사항 구조를 정해진 기획서 양식에 맞춰 Word 바이트로 만든다.
def render_planning_docx(data: Mapping, *, font_name: str = "Malgun Gothic") -> bytes:
    from core.rule_catalog import compact_document_view
    
    # 중첩된 읽기 전용 데이터를 일반 딕셔너리와 목록으로 변환한다.
    def plain(value):
        if isinstance(value, Mapping):
            return {k: plain(v) for k, v in value.items()}
        if isinstance(value, list):
            return [plain(v) for v in value]
        return value
    try:
        data = compact_document_view(plain(data))
    except ValueError as exc:
        raise PlanningDocumentError(str(exc)) from exc
    _check_object(data, ("overview", *(key for key, _, _ in SECTIONS)), "$")
    overview = data.get("overview") or {}
    _check_object(overview, COVER, "overview")
    for key, _, blocks in SECTIONS:
        record = data.get(key) or {}
        _check_object(record, tuple(field for _, fields in blocks for field in fields if field != "done_criteria") + (("project_type",) if key == "release_scope" else ()), key)
        for label, fields in blocks:
            field = fields[0]
            if field in TABLES:
                source = record.get("features", []) if field == "done_criteria" else record.get(field, [])
                if source is not None and not isinstance(source, list):
                    raise PlanningDocumentError(f"{key}.{field}: 배열 또는 null이 필요합니다.")
            else:
                _combine(record, fields, key)

    doc = Document()
    _format_document(doc, font_name)
    project_name = _value(overview, "project_name", "overview")
    doc.core_properties.title = (project_name or "서비스·기능 기획서")[:255]
    doc.add_heading(project_name or "[ 프로젝트명 ]", level=0)
    paragraph = doc.add_paragraph()
    paragraph.add_run("프로젝트 유형  ").bold = True
    paragraph.add_run(_value(data.get("release_scope") or {}, "project_type", "release_scope") or "—")
    for key in ("team_name", "team_members", "written_on"):
        paragraph = doc.add_paragraph()
        paragraph.add_run(f"{COVER[key]}  ").bold = True
        paragraph.add_run(_value(overview, key, "overview") or "—")
    _add_field(doc, COVER["summary"], _value(overview, "summary", "overview"))
    doc.add_heading("목차", level=2)
    for key, section_title, _ in SECTIONS:
        doc.add_paragraph(section_title)
    doc.add_paragraph("작성 기준: 확정 JSON 값만 반영하며, 미정·제외·미승인 상태를 혼동하지 않습니다.")

    _page_break(doc)
    _add_section(doc, SECTIONS[0][1], data.get("user_problem") or {}, SECTIONS[0][2])
    _add_section(doc, SECTIONS[1][1], data.get("goals") or {}, SECTIONS[1][2])

    _page_break(doc)
    scope = data.get("release_scope") or {}
    _add_section(doc, SECTIONS[2][1], scope, SECTIONS[2][2][:3])

    _page_break(doc)
    _add_section(doc, SECTIONS[2][1] + " (계속)", scope, SECTIONS[2][2][3:])

    for key, title, fields in SECTIONS[3:]:
        _page_break(doc)
        _add_section(doc, title, data.get(key) or {}, fields)

    output = BytesIO()
    doc.save(output)
    return output.getvalue()

# LibreOffice 프로그램을 외부 프로세스로 실행해 DOCX 바이트를 PDF 바이트로 바꿈(LibreOffice 사용)
# 임시 Word 파일을 LibreOffice로 변환하고 실제 PDF 바이트를 검증해 반환한다.
def convert_docx_to_pdf(docx_bytes: bytes, *, soffice: str | Path | None = None) -> bytes:
    if soffice is None:
        soffice = shutil.which("soffice.com") or shutil.which("soffice")
        if not soffice and os.name == "nt":
            candidate = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "LibreOffice/program/soffice.com"
            soffice = candidate if candidate.is_file() else None
    if not soffice:
        raise PlanningDocumentError("LibreOffice를 설치하거나 soffice 실행 파일 경로를 지정하세요.")
    with TemporaryDirectory(prefix="planning-") as directory:
        root = Path(directory).resolve()
        source = root / "planning.docx"
        source.write_bytes(docx_bytes)
        try:
            result = subprocess.run(
                [str(soffice), f"-env:UserInstallation={(root / 'profile').as_uri()}",
                 "--headless", "--convert-to", "pdf:writer_pdf_Export", "--outdir", str(root), str(source)],
                capture_output=True, timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PlanningDocumentError(f"LibreOffice 실행 실패: {error}") from error
        pdf = source.with_suffix(".pdf")
        if result.returncode or not pdf.is_file():
            detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
            raise PlanningDocumentError(f"Word를 PDF로 변환하지 못했습니다. {detail}")
        content = pdf.read_bytes()
        if not content.startswith(b"%PDF-"):
            raise PlanningDocumentError("변환 결과가 올바른 PDF 파일이 아닙니다.")
        return content

#  이 파일을 Python 명령으로 직접 실행할 때 사용하는 진입 함수
# 요구사항 JSON을 읽어 DOCX와 PDF를 함께 저장
# 명령줄에서 요구사항 JSON을 읽어 Word와 PDF 파일을 생성한다.
def main() -> None:
    parser = argparse.ArgumentParser(description='V18.42 요구사항 JSON을 지정된 기획서 양식의 Word로 작성하고 PDF로 변환한다.')
    parser.add_argument("json_file", type=Path)
    parser.add_argument("output_stem", type=Path, help="확장자를 제외한 출력 파일 경로")
    parser.add_argument("--soffice", help="LibreOffice 실행 파일 경로")
    parser.add_argument("--font", default="Malgun Gothic", help="설치된 한글 글꼴 이름")
    args = parser.parse_args()
    try:
        docx_path = Path(f"{args.output_stem}.docx")
        pdf_path = Path(f"{args.output_stem}.pdf")
        if args.json_file.resolve() in {docx_path.resolve(), pdf_path.resolve()}:
            raise PlanningDocumentError("출력 경로는 입력 파일과 달라야 합니다.")
        data = json.loads(args.json_file.read_text(encoding="utf-8-sig"))
        docx = render_planning_docx(data, font_name=args.font)
        pdf = convert_docx_to_pdf(docx, soffice=args.soffice)
        docx_path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=docx_path.parent) as directory:
            staging = Path(directory)
            (staging / docx_path.name).write_bytes(docx)
            (staging / pdf_path.name).write_bytes(pdf)
            for path in (docx_path, pdf_path):
                (staging / path.name).replace(path)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
