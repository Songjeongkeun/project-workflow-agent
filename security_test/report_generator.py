"""
보안 테스트 결과 PDF 보고서 생성
"""
import os
import re

from pathlib import Path
from xml.sax.saxutils import escape
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, LongTable, TableStyle, PageBreak

FIELDS = ('id', 'test_name', 'input_action', 'expected_result', 'actual_result', 'status', 'note')
HEADERS = ('ID', '검사 항목(목표)', '입력 및 행동', '기대 결과', '실제 결과', '판정', '비고')
STATUSES = {'PASS', 'FAIL', 'NOT_APPLICABLE', 'NOT_TESTED'}


def register_fonts():
    """PDF 출력에 사용할 한글 폰트 등록"""
    windows = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    font_dirs = [
        windows,
        Path.home() / 'Library/Fonts',
        Path('/Library/Fonts'),
        Path('/System/Library/Fonts/Supplemental'),
        Path('/usr/share/fonts/truetype/nanum'),
        Path.home() / '.local/share/fonts',
        Path(__file__).resolve().parent / 'fonts'
    ]
    font_pairs = [
        ('malgun.ttf', 'malgunbd.ttf'),
        ('NanumGothic.ttf', 'NanumGothicBold.ttf')
    ]

    for font_dir in font_dirs:
        for regular_name, bold_name in font_pairs:
            regular = font_dir / regular_name
            bold = font_dir / bold_name

            if regular.is_file() and bold.is_file():
                pdfmetrics.registerFont(TTFont('QA-Regular', str(regular)))
                pdfmetrics.registerFont(TTFont('QA-Bold', str(bold)))
                return

    raise FileNotFoundError('맑은 고딕 또는 나눔고딕 폰트를 설치하세요.')


def generate_report(
    program_name: str,
    sca_results: list[dict],
    static_results: list[dict],
    dynamic_results: list[dict],
    output_dir: str | Path = 'outputs'
) -> Path:
    """세 가지 보안 검사 결과를 PDF로 출력"""
    if not program_name.strip():
        raise ValueError('프로그램명이 필요합니다.')

    sections = [
        ('1. 의존성 검사 (SCA)', sca_results),
        ('2. 정적 보안 검사 (SAST)', static_results),
        ('3. 동적 보안 검사', dynamic_results)
    ]

    for _, rows in sections:
        if not rows:
            raise ValueError('검사 결과가 비어 있습니다.')

        for row in rows:
            if not all(key in row for key in FIELDS):
                raise ValueError(f'필수 필드 누락: {row.get("id")}')
            if row['status'] not in STATUSES:
                raise ValueError(f'잘못된 판정: {row["status"]}')

    register_fonts()

    title = f'{program_name}_security_qa'
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title).rstrip('. ')
    path = Path(output_dir) / f'{safe_name}.pdf'
    path.parent.mkdir(parents=True, exist_ok=True)

    doc = SimpleDocTemplate(
        str(path), pagesize=landscape(A4),
        leftMargin=30, rightMargin=30, topMargin=30, bottomMargin=30,
        title=title
    )

    base = ParagraphStyle('body', fontName='QA-Regular', fontSize=9, leading=13,
                        wordWrap='CJK', splitLongWords=True)
    head = ParagraphStyle('head', parent=base, fontName='QA-Bold', alignment=1)
    center = ParagraphStyle('center', parent=base, alignment=1, wordWrap=None)
    heading = ParagraphStyle('heading', parent=base, fontName='QA-Bold',
                            fontSize=13, leading=19, spaceBefore=14,
                            spaceAfter=8, keepWithNext=True)
    title_style = ParagraphStyle('title', parent=heading, fontSize=21,
                                leading=27, alignment=1, spaceBefore=0, spaceAfter=16)

    def para(value, style=base):
        """입력값을 ReportLab Paragraph로 변환"""
        value = '-' if value is None or value == '' else str(value)
        return Paragraph(escape(value).replace('\n', '<br/>'), style)

    def table(rows):
        """상세 검사 결과표 생성"""
        cells = [[para(h, head) for h in HEADERS]]

        for row in rows:
            cells.append([
                para(row[k], center if k in ('id', 'status') else base)
                for k in FIELDS
            ])

        widths = [doc.width * ratio for ratio in (
            0.10, 0.13, 0.16, 0.13, 0.18, 0.12, 0.18
        )]
        t = LongTable(cells, colWidths=widths, repeatRows=1,
                    splitByRow=1, splitInRow=0, hAlign='LEFT')

        t.setStyle(TableStyle([
            ('GRID', (0, 0), (-1, -1), .45, colors.HexColor('#a3a3a3')),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#eeeeee')),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5)
        ]))
        return t

    story = [para(title, title_style)]

    for index, (section_title, rows) in enumerate(sections):
        if index > 0:
            story.append(PageBreak())

        story.extend([para(section_title, heading), table(rows)])

    def page_number(canvas, doc):
        """페이지 우측 하단에 페이지 번호 출력"""
        canvas.setFont('QA-Regular', 8)
        canvas.drawRightString(doc.pagesize[0] - 30, 16, str(doc.page))

    doc.build(story, onFirstPage=page_number, onLaterPages=page_number)
    return path