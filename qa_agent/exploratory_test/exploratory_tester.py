"""
1차 블랙박스 탐색 테스트 실행
실행: python exploratory_tester.py <실행 URL>
"""
import re
from uuid import uuid4
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from codex_app_server import run_codex_with_approvals
from schemas import (TestChecklist, TestResults, TestResult, TestStatus,
                     EvidenceType, VerifiedTestResult, VerifiedTestResults)

BASE_DIR = Path(__file__).resolve().parent
CHECKLIST_PATH = BASE_DIR / "checklists" / "exploratory_checklist.json"
PROMPT_PATH = BASE_DIR / "prompts" / "exploratory_prompt.txt"


def load_checklist() -> TestChecklist:
    """1차 검사 가이드라인 로드 및 ID 중복 확인"""
    checklist = TestChecklist.model_validate_json(
        CHECKLIST_PATH.read_text(encoding="utf-8")
    )
    ids = [item.id for item in checklist.items]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("체크리스트가 비어 있거나 ID가 중복되었습니다.")
    if any(not re.fullmatch(r"EXP-\d{2}-\d{2}", id_) for id_ in ids):
        raise ValueError("1차 체크리스트 ID 형식이 잘못되었습니다.")
    return checklist


def build_prompt(url: str, checklist: TestChecklist) -> str:
    """실행 URL과 체크리스트만 프롬프트에 전달"""
    template = Template(PROMPT_PATH.read_text(encoding="utf-8"))
    return template.substitute(
        url=url,
        checklist=checklist.model_dump_json(indent=2)
    )


def validate_results(data: dict, checklist: TestChecklist) -> TestResults:
    """결과 형식, ID, 검사명 및 판정 사유 검증"""
    results = TestResults.model_validate(data)
    expected = {item.id: item for item in checklist.items}
    found = {}
    additional = []

    for result in results.results:
        if result.id in found:
            raise ValueError(f"중복 결과 ID: {result.id}")
        if result.id in expected:
            if result.test_name != expected[result.id].test_name:
                raise ValueError(f"검사항목명 불일치: {result.id}")
        elif re.fullmatch(r"EXP-ADD-\d{3,}", result.id):
            additional.append(result)
        else:
            raise ValueError(f"정의되지 않은 결과 ID: {result.id}")

        if result.status != TestStatus.PASS and result.note.strip() in ("", "-"):
            raise ValueError(f"판정 사유 누락: {result.id}")
        if result.status in (TestStatus.PASS, TestStatus.FAIL):
            for field in ("input_action", "expected_result", "actual_result"):
                if getattr(result, field).strip() in ("", "-"):
                    raise ValueError(f"검사 내용 누락: {result.id} / {field}")
        found[result.id] = result

    # 모델이 누락한 항목은 성공으로 추정하지 않고 미검사로 기록
    ordered = []
    for item in checklist.items:
        if item.id not in found:
            print(f"[결과 누락 - NOT_TESTED] {item.id}")
            found[item.id] = TestResult(
                id=item.id, test_name=item.test_name,
                input_action="-", expected_result="-", actual_result="-",
                status=TestStatus.NOT_TESTED,
                note="Codex 응답에 결과가 없어 검사 수행 여부를 확인할 수 없음"
            )
        ordered.append(found[item.id])

    return TestResults(results=ordered + additional)


def normalize_tool_name(name: str) -> str:
    """Playwright MCP의 전체 도구명과 짧은 도구명을 동일한 형식으로 변환한다."""
    return name.strip().removeprefix("mcp__playwright__")


def verify_evidence(results: TestResults, records: list[dict],
                    evidence_path: Path) -> VerifiedTestResults:
    """모델이 인용한 관찰 문구를 현재 실행의 성공한 MCP 기록과 대조."""
    def normalize(value: str) -> str:
        return " ".join(value.split())

    verified = []
    for result in results.results:
        ids = []
        invalid = False
        for evidence in result.evidence:
            if evidence.evidence_type != EvidenceType.BROWSER:
                invalid = True
                continue
            quote = normalize(evidence.observation)
            if len(quote) < 8 or not evidence.source.strip() or not normalize_tool_name(evidence.tool).startswith("browser_"):
                invalid = True
                continue
            matches = [record["evidence_id"] for record in records
                       if record.get("success") is True
                       and normalize_tool_name(record.get("tool") or "") == normalize_tool_name(evidence.tool)
                       and quote in normalize(record.get("observation") or "")
                       and record.get("evidence_id")]
            if not matches:
                invalid = True
            ids.extend(matches)

        item = VerifiedTestResult(**result.model_dump(), evidence_ids=list(dict.fromkeys(ids)))
        if item.status != TestStatus.NOT_TESTED and (invalid or not ids):
            original = item.status.value
            item.status = TestStatus.NOT_TESTED
            item.note = f"[증거 확인 불가: 기존 판정 {original}] {item.note}"
            print(f"[증거 확인 불가 - NOT_TESTED] {item.id}")
        verified.append(item)
    return VerifiedTestResults(results=verified, evidence_log=str(evidence_path))


def run_exploratory_test(url: str, timeout: int = 1800) -> VerifiedTestResults:
    """독립된 작업 폴더에서 1차 탐색 테스트를 수행하고 결과 반환"""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("http:// 또는 https:// 형식의 실행 URL을 입력하세요.")
    if timeout <= 0:
        raise ValueError("timeout은 양수여야 합니다.")

    checklist = load_checklist()
    prompt = build_prompt(url, checklist)
    print(f"[1차 탐색 테스트] {url}")
    print(f"[검사항목] {len(checklist.items)}개")

    # 프로젝트 외부의 빈 작업 폴더 사용. OS 수준 파일 접근 격리는 아님.
    # Windows에서 하위 프로세스가 폴더를 잠그는 경우 원래 오류를 가리지 않도록 함.
    records = []
    evidence_path = BASE_DIR / "outputs" / "tool_logs" / f"playwright_{uuid4().hex}.jsonl"
    with TemporaryDirectory(prefix="qa_blind_", ignore_cleanup_errors=True) as cwd:
        data = run_codex_with_approvals(
            prompt=prompt,
            output_schema=TestResults.model_json_schema(),
            cwd=cwd,
            timeout=timeout,
            evidence_path=evidence_path,
            evidence_records=records
        )

    results = verify_evidence(validate_results(data, checklist), records, evidence_path)
    print(f"[1차 테스트 결과 검증 완료] {len(results.results)}개")
    return results