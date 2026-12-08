"""
QA 검사 결과 PDF 보고서 생성 모듈

1차 탐색 테스트와 2차 심화 테스트 결과를 통합하여
종합 검사 결과, 실패 및 미검사 항목, 상세 검사표를 PDF 형식으로 출력
"""
from pathlib import Path
from collections import Counter
import os
import re
from xml.sax.saxutils import escape
# python -m pip install reportlab
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, LongTable, TableStyle, PageBreak, Table

FIELDS = ('id', 'test_name', 'input_action', 'expected_result', 'actual_result', 'status', 'note')
HEADERS = ('ID', '검사 항목(목표)', '입력 및 행동', '기대 결과', '실제 결과', '판정', '비고')
STATUSES = {'PASS', 'FAIL', 'NOT_APPLICABLE', 'NOT_TESTED'}


def register_fonts():
    """
    PDF 출력에 사용할 한글 폰트 등록
    맑은 고딕 또는 나눔고딕의 일반체와 굵은체
    """
    windows = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'

    # 운영체제별 폰트 경로
    font_dirs = [
        windows,
        Path.home() / 'Library/Fonts',
        Path('/Library/Fonts'),
        Path('/System/Library/Fonts/Supplemental'),
        Path('/usr/share/fonts/truetype/nanum'),
        Path.home() / '.local/share/fonts',
        Path(__file__).resolve().parent / 'fonts',
    ]
    # 지원 폰트
    font_pairs = [
        ('malgun.ttf', 'malgunbd.ttf'),
        ('NanumGothic.ttf', 'NanumGothicBold.ttf'),
    ]

    for font_dir in font_dirs:
        for regular_name, bold_name in font_pairs:
            regular = font_dir / regular_name
            bold = font_dir / bold_name

            if regular.is_file() and bold.is_file():
                pdfmetrics.registerFont(
                    TTFont('QA-Regular', str(regular))
                )
                pdfmetrics.registerFont(
                    TTFont('QA-Bold', str(bold))
                )
                return
    raise FileNotFoundError('맑은 고딕 또는 나눔고딕 폰트를 설치하세요.')


def generate_report(program_name: str, exploratory_results: list[dict],
                    requirement_results: list[dict], output_dir='outputs') -> Path:
    """
    1, 2차 테스트 결과를 통합하여 최종 QA 보고서를 PDF로 생성
    검사 결과의 필수 필드, 판정 상태 및 사유를 검증하고, 종합 검사 결과, 실패 및 미검사 항목 등을 구성
    """
    if not program_name.strip():
        raise ValueError('프로그램명이 필요합니다.')
    for rows in (exploratory_results, requirement_results):
        if not rows:
            raise ValueError('검사 결과가 비어 있습니다. 미검사 항목도 기록하세요.')
        for row in rows:
            if not all(key in row for key in FIELDS):
                raise ValueError(f'필수 필드 누락: {row.get("id")}')
            if row['status'] not in STATUSES:
                raise ValueError(f'잘못된 판정: {row["status"]}')
            if row['status'] != 'PASS' and str(row['note'] or '').strip() in ('', '-'):
                raise ValueError(f'판정 사유가 필요합니다: {row["id"]}')
    register_fonts()
    title = f'{program_name}_exploratory_qa'
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title).rstrip('. ')
    path = Path(output_dir) / f'{safe_name}.pdf'
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=landscape(A4),
                            leftMargin=30, rightMargin=30, topMargin=30, bottomMargin=30,
                            title=title)
    base = ParagraphStyle('body', fontName='QA-Regular', fontSize=9, leading=13,
                        wordWrap='CJK', splitLongWords=True)
    head = ParagraphStyle('head', parent=base, fontName='QA-Bold', alignment=1)
    center = ParagraphStyle('center', parent=base, alignment=1, wordWrap=None)
    heading = ParagraphStyle('heading', parent=base, fontName='QA-Bold', fontSize=13,
                            leading=19, spaceBefore=14, spaceAfter=8, keepWithNext=True)
    title_style = ParagraphStyle('title', parent=heading, fontSize=21, leading=27,
                                alignment=1, spaceBefore=0, spaceAfter=16)
    def para(value, style=base):
        """입력 값을 ReportLab의 Paragraph로 변환. 빈 값은 '-'로 표시"""
        value = '-' if value is None or value == '' else str(value)
        return Paragraph(escape(value).replace('\n', '<br/>'), style)
    def table(rows):
        """검사 결과 목록을 상세 검사표로 변환"""
        cells = [[para(h, head) for h in HEADERS]]
        for row in rows:
            values = dict(row)
            ids = row.get('evidence_ids') or []
            if ids:
                values['note'] = str(row['note'] or '-') + '\n호출 ID: ' + ', '.join(ids)
            cells.append([para(values[k], center if k in ('id', 'status') else base) for k in FIELDS])
        widths = [83, 110, 122, 108, 108, 105, doc.width - 636]
        t = LongTable(cells, colWidths=widths, repeatRows=1, splitByRow=1, splitInRow=0, hAlign='LEFT')
        t.setStyle(TableStyle([
            ('GRID', (0,0), (-1,-1), .45, colors.HexColor('#a3a3a3')),
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#eeeeee')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('LEFTPADDING', (0,0), (-1,-1), 6), ('RIGHTPADDING', (0,0), (-1,-1), 6),
            ('TOPPADDING', (0,0), (-1,-1), 7), ('BOTTOMPADDING', (0,0), (-1,-1), 7),
        ]))
        return t
    def summary_values(label, rows):
        """검사 결과의 판정별 건수를 집계하고 수행률과 통과율을 계산"""
        counts = Counter(row['status'] for row in rows)
        tested = counts['PASS'] + counts['FAIL']
        applicable = tested + counts['NOT_TESTED']
        rate = lambda n, d: f'{n / d:.1%}' if d else '-'
        return [label, len(rows), counts['PASS'], counts['FAIL'],
                counts['NOT_APPLICABLE'], counts['NOT_TESTED'],
                rate(tested, applicable), rate(counts['PASS'], tested)]

    def summary_table():
        """1, 2차 테스트 결과의 종합 요약표 생성"""
        headers = ['구분', '전체', 'PASS', 'FAIL', 'NOT_APPLICABLE', 'NOT_TESTED', '수행률', '통과율']
        data = [headers, summary_values('1차', exploratory_results),
                summary_values('2차', requirement_results),
                summary_values('합계', exploratory_results + requirement_results)]
        t = Table([[para(v, head if i == 0 else center) for v in r]
                   for i, r in enumerate(data)], colWidths=[doc.width * f for f in
                (.12, .08, .09, .09, .19, .17, .13, .13)])
        t.setStyle(TableStyle([('GRID', (0,0), (-1,-1), .45, colors.HexColor('#a3a3a3')),
                            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#eeeeee')),
                            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                            ('TOPPADDING', (0,0), (-1,-1), 7),
                            ('BOTTOMPADDING', (0,0), (-1,-1), 7)]))
        return t

    def issue_table(rows, status):
        """
        지정된 판정 상태에 해당하는 검사 항목을 추출하여 요약표 생성
        FAIL 및 NOT_TESTED 항목의 검사 ID, 검사명, 실제 결과, 판정 사유, Playwright 호출 ID를 표시
        """
        selected = [r for r in rows if r['status'] == status]
        if not selected:
            return para('해당 항목 없음')
        cells = [[para(h, head) for h in ('ID', '검사 항목', '실제 결과', '비고 / 사유', '호출 ID')]]
        for r in selected:
            cells.append([para(r['id']), para(r['test_name']), para(r['actual_result']),
                        para(r['note']), para(', '.join(r.get('evidence_ids') or []) or '-')])
        t = LongTable(cells, colWidths=[doc.width * f for f in (.13,.19,.26,.27,.15)],
                    repeatRows=1, splitByRow=1, splitInRow=0)
        t.setStyle(TableStyle([('GRID', (0,0), (-1,-1), .45, colors.HexColor('#a3a3a3')),
                            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#eeeeee')),
                            ('VALIGN', (0,0), (-1,-1), 'TOP')]))
        return t

    all_rows = exploratory_results + requirement_results
    counts = Counter(r['status'] for r in all_rows)
    story = [para(title, title_style), para('종합 검사 결과', heading), summary_table(),
            Spacer(1, 10),
            para('수행률 = (PASS + FAIL) / (PASS + FAIL + NOT_TESTED). 통과율 = PASS / (PASS + FAIL). 분모가 0이면 -로 표시.'),
            para('합계는 두 단계의 검사 결과 건수이며, 중복 검사 및 추가 검사를 포함합니다.'),
            para(f'실패 항목 {counts["FAIL"]}건 / 미검사 항목 {counts["NOT_TESTED"]}건. 실패 항목 수는 독립 결함 수가 아닙니다.'),
            para('호출 ID는 단계별 로그에 대응합니다. 호출 기록 일치는 판정의 정확성을 완전히 증명하지 않으며, 정적 분석 근거에는 호출 ID가 없을 수 있습니다.'),
            PageBreak(), para('실패 항목 요약 (FAIL)', heading), issue_table(all_rows, 'FAIL'),
            para('미검사 항목 및 사유 (NOT_TESTED)', heading), issue_table(all_rows, 'NOT_TESTED'),
            PageBreak(), para('1. 1차 탐색 테스트 (사전 정보 없음)', heading), table(exploratory_results),
            PageBreak(), para('2. 2차 심화 테스트 (사전 정보 있음)', heading), table(requirement_results)]
    def page_number(canvas, doc):
        """PDF 각 페이지 우측 하단에 페이지 번호 출력"""
        canvas.setFont('QA-Regular', 8)
        canvas.drawRightString(doc.pagesize[0] - 30, 16, str(doc.page))
    doc.build(story, onFirstPage=page_number, onLaterPages=page_number)
    return path