"""
2차 요구사항 기반 기능 검증 및 심화 탐색 테스트 실행
실행: python requirement_tester.py <실행 URL> --source <소스 폴더> --context <자료 파일> ...
"""
import re
from uuid import uuid4
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from codex_app_server import run_codex_with_approvals
from schemas import (TestChecklist, TestResults, TestResult, TestStatus,
                     EvidenceType, VerifiedTestResult, VerifiedTestResults)

BASE_DIR = Path(__file__).resolve().parent
CHECKLIST_PATH = BASE_DIR / "checklists" / "requirement_checklist.json"
PROMPT_PATH = BASE_DIR / "prompts" / "requirement_prompt.txt"


def load_checklist() -> TestChecklist:
    """2차 검사 가이드라인 로드 및 ID 중복 확인"""
    checklist = TestChecklist.model_validate_json(
        CHECKLIST_PATH.read_text(encoding="utf-8")
    )
    ids = [item.id for item in checklist.items]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("체크리스트가 비어 있거나 ID가 중복되었습니다.")
    if any(not re.fullmatch(r"REQ-\d{2}-\d{2}", id_) for id_ in ids):
        raise ValueError("2차 체크리스트 ID 형식이 잘못되었습니다.")
    return checklist


def load_project_context(paths: list[str | Path]) -> str:
    """확정된 기획서, 명세서, 화면 계획 및 디자인 컨텍스트 읽기"""
    if not paths:
        raise ValueError("최소 하나의 확정 자료를 제공하세요.")
    sections = []
    for value in paths:
        path = Path(value).resolve(strict=True)
        files = sorted(p for p in path.rglob("*") if p.is_file()
                       and p.suffix.lower() in (".json", ".txt", ".md")) if path.is_dir() else [path]
        if not files:
            raise ValueError(f"자료 파일이 없습니다: {path}")
        for file in files:
            if file.suffix.lower() not in (".json", ".txt", ".md"):
                raise ValueError(f"지원하지 않는 자료 형식(JSON/TXT/MD만 지원): {file}")
            content = file.read_text(encoding="utf-8-sig")
            if not content.strip():
                raise ValueError(f"빈 자료 파일: {file}")
            sections.append(f"[자료: {file.resolve()}]\n{content}")
    return "\n\n".join(sections)


def build_prompt(url: str, checklist: TestChecklist, project_context: str,
                 source_path: Path, first_results: TestResults) -> str:
    """2차 테스트 입력 자료를 기존 프롬프트에 삽입"""
    template = Template(PROMPT_PATH.read_text(encoding="utf-8"))
    return template.substitute(
        url=url,
        checklist=checklist.model_dump_json(indent=2),
        project_context=project_context,
        source_path=str(source_path),
        first_results=first_results.model_dump_json(indent=2)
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
        elif re.fullmatch(r"REQ-ADD-\d{3,}", result.id):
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


def verify_evidence(results: TestResults, records: list[dict], evidence_path: Path,
                    source: Path, context_paths: list[str | Path]) -> VerifiedTestResults:
    """브라우저 로그와 허용된 자료/소스의 직접 인용을 대조한다."""
    def normalize(value: str) -> str:
        return " ".join(value.split())

    context_files = set()
    for value in context_paths:
        path = Path(value).resolve()
        files = path.rglob("*") if path.is_dir() else [path]
        context_files.update(f.resolve() for f in files if f.is_file()
                             and f.suffix.lower() in (".json", ".txt", ".md"))
    cache = {}

    def static_matches(evidence) -> bool:
        try:
            path = Path(evidence.source)
            path = (source / path).resolve() if not path.is_absolute() else path.resolve()
            if path not in context_files:
                if not path.is_relative_to(source):
                    return False
                relative = path.relative_to(source)
                if any(part.startswith(".") or part.lower() in {"node_modules", "venv", "__pycache__", "dist", "build"}
                       for part in relative.parts):
                    return False
                if path.suffix.lower() not in {".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".vue", ".svelte", ".java", ".kt", ".cs", ".go", ".rs", ".rb", ".php", ".sql", ".json", ".md", ".txt", ".xml", ".cpp", ".c", ".h", ".swift"}:
                    return False
            if not path.is_file() or path.stat().st_size > 2_000_000:
                return False
            if path not in cache:
                cache[path] = normalize(path.read_text(encoding="utf-8-sig"))
            quote = normalize(evidence.observation)
            return len(quote) >= 8 and quote in cache[path]
        except (OSError, ValueError, RuntimeError):
            return False

    verified = []
    for result in results.results:
        ids = []
        static_ok = False
        invalid = False
        for evidence in result.evidence:
            if evidence.evidence_type == EvidenceType.BROWSER:
                quote = normalize(evidence.observation)
                matches = [r["evidence_id"] for r in records
                           if len(quote) >= 8 and evidence.source.strip()
                           and normalize_tool_name(evidence.tool).startswith("browser_")
                           and r.get("success") is True and normalize_tool_name(r.get("tool") or "") == normalize_tool_name(evidence.tool)
                           and r.get("evidence_id") and quote in normalize(r.get("observation") or "")]
                ids.extend(matches)
                invalid |= not bool(matches)
            elif evidence.evidence_type == EvidenceType.STATIC:
                matched = static_matches(evidence)
                static_ok |= matched
                invalid |= not matched
            else:
                invalid = True
        item = VerifiedTestResult(**result.model_dump(), evidence_ids=list(dict.fromkeys(ids)))
        # 원인 분석 자체는 정적 검사 허용. 그 외 동작 판정에는 실행 증거 필요.
        static_only = item.id in {"REQ-08-06", "REQ-10-03"}
        sufficient = (static_ok if item.status == TestStatus.NOT_APPLICABLE
                      else (static_ok if static_only else bool(ids)))
        if item.status != TestStatus.NOT_TESTED and (invalid or not sufficient):
            item.note = f"[증거 확인 불가: 기존 판정 {item.status.value}] {item.note}"
            item.status = TestStatus.NOT_TESTED
            print(f"[증거 확인 불가 - NOT_TESTED] {item.id}")
        verified.append(item)
    return VerifiedTestResults(results=verified, evidence_log=str(evidence_path))


def run_requirement_test(
    url: str,
    source_path: str | Path,
    context_paths: list[str | Path],
    first_results: TestResults,
    timeout: int = 1800
) -> VerifiedTestResults:
    """동일 프로그램의 요구사항 기반 검증 및 심화 탐색 결과 반환"""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("http:// 또는 https:// 형식의 실행 URL을 입력하세요.")
    if timeout <= 0:
        raise ValueError("timeout은 양수여야 합니다.")
    source = Path(source_path).resolve(strict=True)
    if not source.is_dir():
        raise ValueError("소스 코드 경로는 폴더여야 합니다.")
    if not isinstance(first_results, TestResults) or not first_results.results:
        raise ValueError("1차 테스트 결과가 필요합니다.")
    if any(not r.id.startswith("EXP-") for r in first_results.results):
        raise ValueError("1차 테스트 결과 ID가 올바르지 않습니다.")

    checklist = load_checklist()
    context = load_project_context(context_paths)
    prompt = build_prompt(url, checklist, context, source, first_results)
    print(f"[2차 심화 테스트] {url}")
    print(f"[검사항목] {len(checklist.items)}개")

    # 2차는 소스 코드 읽기를 허용한다. App Server의 읽기 전용 설정 유지.
    records = []
    evidence_path = BASE_DIR / "outputs" / "tool_logs" / f"playwright_{uuid4().hex}.jsonl"
    data = run_codex_with_approvals(
        prompt=prompt,
        output_schema=TestResults.model_json_schema(),
        cwd=source,
        timeout=timeout,
        evidence_path=evidence_path,
        evidence_records=records
    )
    results = verify_evidence(validate_results(data, checklist), records, evidence_path, source, context_paths)
    print(f"[2차 테스트 결과 검증 완료] {len(results.results)}개")
    return results