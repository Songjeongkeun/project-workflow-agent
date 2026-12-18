"""A06 QA 1차 탐색 실행기. a06_qa.py가 별도 프로세스로 부른다.

qa_agent/exploratory_test/main.py는 1차 탐색과 2차 요구사항 검사를 항상 함께 돌리고, 보고서도 두 단계 결과를 다 요구한다.
2차는 기획서·완료 조건으로 요구사항을 확인하는 검사라 A04 테스트 에이전트와 겹친다. 그래서 1차 탐색과 PDF 보고서만 만든다.
팀원 코드(qa_agent)는 고치지 않고 함수만 불러 쓴다.

    python qa_phase1.py <URL> --program-name 이름 --run-dir 결과폴더 --output-dir 보고서폴더 --timeout 초

run-dir에 보안 검사 결과(security.json, static_result.json, dynamic_result.json)가 있으면 보고서에 함께 넣는다.
run-dir에 exploratory_result.json이 이미 있으면 다시 검사하지 않고 보고서만 만든다 (예: PDF 만들기에서 실패한 뒤 [다시 시도]).
끝나면 "[QA 완료] <PDF 경로>"를 찍는다 (a06_qa._report_pdf가 읽는다).
"""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
QA_DIR = HERE / "qa_agent" / "exploratory_test"
# 이 폴더(backend/agents)에는 Orbit의 schemas.py가 있다. qa_agent의 schemas가 잡히도록 이 폴더를 빼고 QA 폴더를 맨 앞에 둔다
sys.path[:] = [str(QA_DIR)] + [p for p in sys.path if p and Path(p).resolve() != HERE]

from exploratory_tester import load_checklist, run_exploratory_test, validate_results  # noqa: E402
from report_generator import FIELDS, HEADERS, STATUSES, register_fonts  # noqa: E402
from schemas import TestResult, TestResults, VerifiedTestResults  # noqa: E402

RESULT = "exploratory_result.json"
SECURITY = (("정적 보안", "static_result.json"), ("동적 보안", "dynamic_result.json"))
SECURITY_TEXT = {"pass": "통과", "fail": "문제 있음", "error": "오류", "not_run": "하지 않음"}


def _saved(path: Path):
    """끝낸 1차 결과를 다시 읽는다 (qa_agent main.py와 같은 검증)."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    if "evidence_log" in saved:
        results = VerifiedTestResults.model_validate(saved)
        plain = TestResults(results=[TestResult.model_validate(r.model_dump(exclude={"evidence_ids"})) for r in results.results])
        validate_results(plain.model_dump(), load_checklist())
        return results
    return validate_results(saved, load_checklist())


def _save(path: Path, results) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(results.model_dump_json(indent=2), encoding="utf-8")
    temp.replace(path)


def _security(run_dir: Path) -> tuple[dict, list[tuple[str, list[dict]]]]:
    """a06_qa가 남긴 보안 검사 상태와 정적·동적 판정. 아직 하지 않았으면 빈 값."""
    path = run_dir / "security.json"
    if not path.exists():
        return {}, []
    sections = [(name, json.loads((run_dir / file).read_text(encoding="utf-8"))["results"])
                for name, file in SECURITY if (run_dir / file).exists()]
    return json.loads(path.read_text(encoding="utf-8")), sections


def report(program_name: str, rows: list[dict], output_dir: Path, security: dict | None = None,
           sections: list[tuple[str, list[dict]]] = ()) -> Path:
    """1차 탐색과 보안 검사 결과로 QA 보고서 PDF를 만든다. 모양과 판정 규칙은 qa_agent 보고서를 따른다."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    if not rows:
        raise ValueError("검사 결과가 비어 있습니다. 미검사 항목도 기록하세요.")
    for row in rows:
        if not all(k in row for k in FIELDS):
            raise ValueError(f"필수 필드 누락: {row.get('id')}")
        if row["status"] not in STATUSES:
            raise ValueError(f"잘못된 판정: {row['status']}")
        if row["status"] != "PASS" and str(row["note"] or "").strip() in ("", "-"):
            raise ValueError(f"판정 사유가 필요합니다: {row['id']}")

    register_fonts()
    title = f"{program_name}_exploratory_qa"
    path = output_dir / (re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).rstrip(". ") + ".pdf")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=landscape(A4), leftMargin=30, rightMargin=30,
                            topMargin=30, bottomMargin=30, title=title)
    base = ParagraphStyle("body", fontName="QA-Regular", fontSize=9, leading=13, wordWrap="CJK", splitLongWords=True)
    head = ParagraphStyle("head", parent=base, fontName="QA-Bold", alignment=1)
    center = ParagraphStyle("center", parent=base, alignment=1, wordWrap=None)
    heading = ParagraphStyle("heading", parent=base, fontName="QA-Bold", fontSize=13, leading=19,
                             spaceBefore=14, spaceAfter=8, keepWithNext=True)
    title_style = ParagraphStyle("title", parent=heading, fontSize=21, leading=27, alignment=1, spaceBefore=0, spaceAfter=16)
    grid = [("GRID", (0, 0), (-1, -1), .45, colors.HexColor("#a3a3a3")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee"))]

    def para(value, style=base):
        value = "-" if value is None or value == "" else str(value)
        return Paragraph(escape(value).replace("\n", "<br/>"), style)

    every = [("1차 탐색", rows), *sections]
    all_rows = [r for _, part in every for r in part]
    counts = Counter(r["status"] for r in all_rows)
    rate = lambda n, d: f"{n / d:.1%}" if d else "-"  # noqa: E731

    def summary_row(name, part):
        c = Counter(r["status"] for r in part)
        tested = c["PASS"] + c["FAIL"]
        return [para(v, center) for v in (name, len(part), c["PASS"], c["FAIL"], c["NOT_APPLICABLE"], c["NOT_TESTED"],
                                          rate(tested, tested + c["NOT_TESTED"]), rate(c["PASS"], tested))]

    summary = Table([
        [para(h, head) for h in ("구분", "전체", "PASS", "FAIL", "NOT_APPLICABLE", "NOT_TESTED", "수행률", "통과율")],
        *[summary_row(name, part) for name, part in every],
    ], colWidths=[doc.width * f for f in (.12, .08, .09, .09, .19, .17, .13, .13)])
    summary.setStyle(TableStyle(grid + [("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))

    def issues(status):
        picked = [r for r in all_rows if r["status"] == status]
        if not picked:
            return para("해당 항목 없음")
        cells = [[para(h, head) for h in ("ID", "검사 항목", "실제 결과", "비고 / 사유", "호출 ID")]]
        cells += [[para(r["id"]), para(r["test_name"]), para(r["actual_result"]), para(r["note"]),
                   para(", ".join(r.get("evidence_ids") or []) or "-")] for r in picked]
        t = LongTable(cells, colWidths=[doc.width * f for f in (.13, .19, .26, .27, .15)], repeatRows=1, splitByRow=1, splitInRow=0)
        t.setStyle(TableStyle(grid + [("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return t

    def detail(part):
        cells = [[para(h, head) for h in HEADERS]]
        for r in part:
            values = dict(r)
            if r.get("evidence_ids"):
                values["note"] = str(r["note"] or "-") + "\n호출 ID: " + ", ".join(r["evidence_ids"])
            cells.append([para(values[k], center if k in ("id", "status") else base) for k in FIELDS])
        t = LongTable(cells, colWidths=[83, 110, 122, 108, 108, 105, doc.width - 636], repeatRows=1,
                      splitByRow=1, splitInRow=0, hAlign="LEFT")
        t.setStyle(TableStyle(grid + [("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                      ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                                      ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
        return t

    titles = {"정적 보안": "정적 보안 검사 (SAST: Semgrep, Codex)", "동적 보안": "동적 보안 검사 (Codex, Playwright)"}

    story = [
        para(title, title_style), para("종합 검사 결과", heading), summary, Spacer(1, 10),
        para("사전 정보 없이 배포된 화면만 보고 사용자처럼 써 본 탐색 테스트 결과입니다. "
             "요구사항(완료 조건) 검증은 A04 테스트 에이전트가 맡습니다."),
        para("수행률 = (PASS + FAIL) / (PASS + FAIL + NOT_TESTED). 통과율 = PASS / (PASS + FAIL). 분모가 0이면 -로 표시."),
        para(f"실패 항목 {counts['FAIL']}건 / 미검사 항목 {counts['NOT_TESTED']}건. 실패 항목 수는 독립 결함 수가 아닙니다."),
        *[para(f"보안 검사 · {name.removesuffix(' 보안')}: {SECURITY_TEXT[p['status']]} {p['reason']}".rstrip())
          for name, p in (security or {}).items()],
        para("호출 ID는 Playwright 호출 기록에 대응합니다. 호출 기록 일치는 판정의 정확성을 완전히 증명하지 않습니다."),
        PageBreak(), para("실패 항목 요약 (FAIL)", heading), issues("FAIL"),
        para("미검사 항목 및 사유 (NOT_TESTED)", heading), issues("NOT_TESTED"),
        PageBreak(), para("1차 탐색 테스트 (사전 정보 없음)", heading), detail(rows),
    ]
    for name, part in sections:
        story += [PageBreak(), para(titles[name], heading), detail(part)]

    def page_number(canvas, doc):
        canvas.setFont("QA-Regular", 8)
        canvas.drawRightString(doc.pagesize[0] - 30, 16, str(doc.page))

    doc.build(story, onFirstPage=page_number, onLaterPages=page_number)
    return path


def run(url: str, program_name: str, run_dir: Path, output_dir: Path, timeout: int) -> Path:
    program_name = program_name.strip()
    if not program_name:
        raise ValueError("프로그램명이 필요합니다.")
    run_dir.mkdir(parents=True, exist_ok=True)
    result_path = run_dir / RESULT
    print(f"[QA 시작] {program_name}")
    print("[1/2] 1차 탐색 테스트")
    if result_path.exists():
        results = _saved(result_path)
        print("[1차 완료 결과 재사용]")
    else:
        results = run_exploratory_test(url=url, timeout=timeout)
        _save(result_path, results)
    print("[2/2] PDF 보고서 생성")
    pdf = report(program_name, results.model_dump(mode="json")["results"], output_dir, *_security(run_dir))
    print(f"[QA 완료] {pdf}")
    return pdf


def main() -> int:
    parser = argparse.ArgumentParser(description="A06 QA 1차 탐색과 PDF 보고서")
    parser.add_argument("url")
    parser.add_argument("--program-name", required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    try:
        run(args.url, args.program_name, args.run_dir.resolve(), args.output_dir.resolve(), args.timeout)
        return 0
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(f"[QA 실패] {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
