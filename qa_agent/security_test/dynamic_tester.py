"""
Codex 및 Playwright MCP 기반 동적 보안 검사
"""

from pathlib import Path
from string import Template
from uuid import uuid4
from urllib.parse import urlsplit

from codex_app_server import run_codex_with_approvals
from schemas import (
    TestStatus, EvidenceType, TestChecklist, TestResults,
    load_checklist, validate_results
)

BASE_DIR = Path(__file__).resolve().parent
CHECKLIST_PATH = BASE_DIR / "checklists" / "dynamic_checklist.json"
PROMPT_PATH = BASE_DIR / "prompts" / "dynamic_prompt.txt"

def validate_target_url(url: str) -> str:
    """검사 대상 실행 URL 검증"""
    url = url.strip()
    parsed = urlsplit(url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("올바른 실행 URL을 입력하세요.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL에 인증 정보를 포함하지 마세요.")

    _ = parsed.port
    return url


def build_prompt(
    url: str,
    workspace: Path,
    checklist: TestChecklist,
    static_results: TestResults
) -> str:
    """동적 보안 검사 프롬프트 생성"""
    template = Template(PROMPT_PATH.read_text(encoding="utf-8"))

    return template.substitute(
        url=url,
        source_path=str(workspace.resolve()),
        checklist=checklist.model_dump_json(indent=2),
        static_results=static_results.model_dump_json(exclude={"results": {"__all__": {"evidence"}}})
    )


def normalize_tool_name(name: str) -> str:
    """Playwright 도구명 정규화"""
    return name.strip().removeprefix("mcp__playwright__")


def verify_dynamic_evidence(
    results: TestResults,
    records: list[dict],
    workspace: Path,
    target_url: str
) -> TestResults:
    """Playwright 실행 기록 및 소스 코드 근거 검증"""
    root = workspace.resolve()
    target = urlsplit(target_url)
    cache = {}

    def normalize(value: str) -> str:
        return " ".join(value.split())

    def origin(url: str) -> tuple:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed.scheme, parsed.hostname, port

    def browser_matches(evidence) -> bool:
        """실제 Playwright 호출 기록과 검사 근거 비교"""
        try:
            if origin(evidence.source) != origin(target.geturl()):
                print("[BROWSER] 검사 URL 불일치")
                return False
        except ValueError:
            print("[BROWSER] 잘못된 검사 URL")
            return False

        quote = normalize(evidence.observation)
        tool = normalize_tool_name(evidence.tool)

        if len(quote) < 8:
            print("[BROWSER] 근거 문자열 길이 부족")
            return False

        matched_records = [
            record for record in records
            if record.get("success") is True
            and normalize_tool_name(record.get("tool") or "") == tool
        ]

        if not matched_records:
            print(f"[BROWSER] 성공한 도구 기록 없음: {tool}")
            return False

        for record in matched_records:
            if quote in normalize(record.get("observation") or ""):
                print(f"[BROWSER 근거 확인] {record.get('evidence_id')}")
                return True

        print(f"[BROWSER] 관찰 원문 불일치: {tool}")
        return False

    def static_matches(evidence) -> bool:
        try:
            path = (root / evidence.source).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                return False
            if any(part.startswith(".") or part.lower() in {
                "node_modules", "venv", "__pycache__", "dist", "build"
            } for part in path.relative_to(root).parts):
                return False

            if path.stat().st_size > 2_000_000:
                return False
            if path not in cache:
                cache[path] = normalize(path.read_text(encoding="utf-8-sig"))

            quote = normalize(evidence.observation)
            return len(quote) >= 8 and quote in cache[path]

        except (OSError, ValueError, RuntimeError):
            return False

    for result in results.results:
        if result.status == TestStatus.NOT_TESTED:
            continue

        browser_ok = False
        static_ok = False
        invalid = False

        for evidence in result.evidence:
            if evidence.evidence_type == EvidenceType.BROWSER:
                matched = browser_matches(evidence)
                browser_ok |= matched
                invalid |= not matched
            elif evidence.evidence_type == EvidenceType.STATIC:
                matched = static_matches(evidence)
                static_ok |= matched
                invalid |= not matched
            else:
                invalid = True

        sufficient = (
            browser_ok or static_ok
            if result.status == TestStatus.NOT_APPLICABLE
            else browser_ok
        )

        print(f"[동적 근거 검증] {result.id}: evidence={len(result.evidence)}, browser_ok={browser_ok}, static_ok={static_ok}, invalid={invalid}")

        if invalid or not sufficient:
            original_status = result.status.value
            result.status = TestStatus.NOT_TESTED
            result.note = f"[근거 확인 불가: 기존 판정 {original_status}] {result.note}"
            result.actual_result = f"[미검증 관찰 결과] {result.actual_result}"
            print(f"[근거 확인 불가 - NOT_TESTED] {result.id}")

    return results


def run_dynamic_test(
    url: str,
    workspace: Path,
    static_results: TestResults,
    timeout: int = 1800
) -> TestResults:
    """전체 동적 보안 검사 실행"""
    url = validate_target_url(url)
    source = workspace.resolve(strict=True)

    if not source.is_dir():
        raise ValueError("소스 코드 폴더가 필요합니다.")

    checklist = load_checklist(CHECKLIST_PATH)
    prompt = build_prompt(url, source, checklist, static_results)

    records = []
    evidence_path = BASE_DIR / "outputs" / "tool_logs" / f"security_{uuid4().hex}.jsonl"

    print(f"[동적 보안 검사 시작] {url}")
    print(f"[검사항목] {len(checklist.items)}개")

    try:
        data = run_codex_with_approvals(
            prompt=prompt,
            output_schema=TestResults.model_json_schema(),
            cwd=source,
            timeout=timeout,
            evidence_path=evidence_path,
            evidence_records=records,
            use_playwright=True,
            target_url=url
        )
    except (OSError, RuntimeError, ValueError, TimeoutError) as error:
        print(f"[동적 보안 검사 실패] {type(error).__name__}")
        return validate_results({"results": []}, checklist)

    results = validate_results(data, checklist)
    results = verify_dynamic_evidence(results, records, source, url)

    print(f"[동적 보안 검사 완료] {len(results.results)}개")
    return results