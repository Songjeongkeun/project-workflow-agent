"""A03 기술 명세(tech_spec)로 API 명세서 Word를 만들고 PDF로 바꾼다. LLM은 쓰지 않는다.

필드 이름은 code_agent/spec_schema.py의 TechSpec을 따른다 (components, apis, data_entities).
PDF 변환은 기획서와 같은 함수(planning_agent의 convert_docx_to_pdf, LibreOffice)를 불러 쓴다.
"""

import re
from datetime import datetime, timedelta, timezone
from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

FILENAME = "API_명세서.pdf"  # 작업 공간 docs/ 아래와 Notion 첨부에 쓰는 이름
INK = RGBColor(0x22, 0x22, 0x22)
MUTED = RGBColor(0x66, 0x66, 0x66)
KST = timezone(timedelta(hours=9), "KST")  # 서버 시간대(UTC)와 상관없이 문서에는 한국 시간을 적는다
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")  # Word XML에 넣을 수 없는 글자


def _text(value) -> str:
    return _CONTROL.sub("", str(value if value is not None else "")).strip()


def _ids(item: dict) -> str:
    return ", ".join([*(item.get("feature_ids") or []), *(item.get("linked_ac_ids") or [])]) or "-"


def _format(doc, font_name: str) -> None:
    for name, size in (("Normal", 9.5), ("Title", 20), ("Heading 1", 14), ("Heading 2", 11.5)):
        style = doc.styles[name]
        style.font.name = font_name
        style.font.size = Pt(size)
        style.font.color.rgb = INK
        fonts = style.element.get_or_add_rPr().get_or_add_rFonts()
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fonts.attrib.pop(qn(f"w:{attribute}"), None)
        fonts.set(qn("w:eastAsia"), font_name)
    doc.styles["Normal"].paragraph_format.space_after = Pt(3)
    doc.styles["Heading 1"].paragraph_format.space_before = Pt(14)
    doc.styles["Heading 2"].paragraph_format.space_before = Pt(10)


def _shade(cell) -> None:
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:fill"), "EEF1F5")
    cell._tc.get_or_add_tcPr().append(shading)


def _widths(table, widths: list[float]) -> None:
    """칸 너비(인치). 본문 폭은 약 6.5인치."""
    table.autofit = False
    for column, w in zip(table.columns, widths):  # LibreOffice는 표의 칸 너비(gridCol)를 본다
        column.width = Inches(w)
    for row in table.rows:
        for cell, w in zip(row.cells, widths):
            cell.width = Inches(w)


def _table(doc, header: list[str], rows: list[list], widths: list[float]) -> None:
    """머리 줄이 있는 표. 행이 없으면 '(없음)' 한 줄."""
    table = doc.add_table(rows=1, cols=len(header))
    table.style = "Table Grid"
    for cell, title in zip(table.rows[0].cells, header):
        cell.text = ""
        cell.paragraphs[0].add_run(title).bold = True
        _shade(cell)
    for row in rows or [["(없음)"] + [""] * (len(header) - 1)]:
        for cell, value in zip(table.add_row().cells, row):
            cell.text = _text(value)
    _widths(table, widths)
    doc.add_paragraph()


def _pairs(doc, rows: list[tuple[str, str]]) -> None:
    """항목 | 내용 두 칸 표 (API 상세)."""
    table = doc.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    for key, value in rows:
        cells = table.add_row().cells
        cells[0].text = ""
        cells[0].paragraphs[0].add_run(key).bold = True
        _shade(cells[0])
        cells[1].text = _text(value) or "-"
    _widths(table, [1.3, 5.2])


def render_docx(spec: dict, *, title: str = "API 명세서", font_name: str = "Malgun Gothic") -> bytes:
    doc = Document()
    _format(doc, font_name)
    doc.add_paragraph(title, style="Title")
    note = doc.add_paragraph(f"Orbit A03이 기술 명세로 만든 문서입니다. 코드와 같은 커밋에 들어 있습니다. ({datetime.now(KST):%Y-%m-%d %H:%M})")
    note.runs[0].font.color.rgb = MUTED

    apis = spec.get("apis") or []
    doc.add_heading("1. API 목록", level=1)
    _table(doc, ["메서드", "경로", "목적", "기능·완료 조건"],
           [[a.get("method"), a.get("path"), a.get("purpose"), _ids(a)] for a in apis], [0.75, 1.75, 2.6, 1.4])

    doc.add_heading("2. API 상세", level=1)
    if not apis:
        doc.add_paragraph("(없음)")
    for a in apis:
        doc.add_heading(_text(f"{a.get('method', '')} {a.get('path', '')}"), level=2)
        _pairs(doc, [("목적", a.get("purpose")), ("요청", a.get("request")), ("응답", a.get("response")),
                     ("기능·완료 조건", _ids(a))])
        errors = a.get("errors") or []
        if errors:
            doc.add_paragraph().add_run("오류").bold = True
            _table(doc, ["상태", "조건", "메시지"], [[e.get("status"), e.get("condition"), e.get("message")] for e in errors],
                   [0.6, 3.3, 2.6])
        else:
            doc.add_paragraph()

    doc.add_heading("3. 데이터", level=1)
    entities = spec.get("data_entities") or []
    if not entities:
        doc.add_paragraph("(없음)")
    for e in entities:
        doc.add_heading(_text(e.get("name")), level=2)
        _table(doc, ["필드", "타입", "필수", "규칙"],
               [[f.get("name"), f.get("data_type"), "예" if f.get("is_required") else "", f.get("rule") or ""] for f in e.get("fields") or []],
               [1.5, 1.4, 0.6, 3.0])
        for c in e.get("constraints") or []:
            doc.add_paragraph(_text(c), style="List Bullet")

    doc.add_heading("4. 구성 요소", level=1)
    _table(doc, ["이름", "역할", "기능"], [[c.get("name"), c.get("role"), _ids(c)] for c in spec.get("components") or []],
           [1.5, 3.6, 1.4])

    revisions = spec.get("revisions") or []
    if revisions:
        doc.add_heading("5. 반려 뒤 수정 내역", level=1)
        note = doc.add_paragraph("아래 수정은 위 명세를 다시 만들지 않고 코드에 바로 반영했습니다. "
                                 "API가 바뀌었을 수 있으니 바뀐 파일을 함께 확인하세요.")
        note.runs[0].font.color.rgb = MUTED
        for i, r in enumerate(revisions, 1):
            doc.add_heading(f"수정 {i} ({_text(r.get('at'))})", level=2)
            _pairs(doc, [("수정 요청", "\n".join(_text(x) for x in r.get("requests") or []) or "-"),
                         ("바뀐 파일", ", ".join(r.get("changed_files") or []) or "-"),
                         ("요약", r.get("summary"))])
            doc.add_paragraph()

    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def render_pdf(spec: dict, **kw) -> bytes:
    """API 명세서 PDF. LibreOffice가 없거나 변환에 실패하면 예외."""
    from agents.planning_agent.document.planning_word import convert_docx_to_pdf

    return convert_docx_to_pdf(render_docx(spec, **kw))
