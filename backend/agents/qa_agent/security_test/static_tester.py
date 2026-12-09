"""
SAST 정적 보안 검사
Semgrep 및 Codex 기반 소스 코드 분석
"""
import json
import subprocess

from pathlib import Path
from string import Template
from typing import TypedDict
from codex_app_server import run_codex_with_approvals
from schemas import (
    TestStatus,
    EvidenceType,
    TestChecklist,
    TestResults,
    load_checklist,
    validate_results
)

BASE_DIR = Path(__file__).resolve().parent
CHECKLIST_PATH = (BASE_DIR / "checklists" / "static_checklist.json")
PROMPT_PATH = (BASE_DIR / "prompts" / "static_prompt.txt")

class SemgrepScanResult(TypedDict):
    status: str # 검사 실행 상태
    report: dict | None # Semprep 원본 JSON 결과
    message: str | None # 오류 및 검사 상태 설명


def run_semgrep(
    workspace: Path,
    timeout: int = 300
) -> SemgrepScanResult:
    """프로젝트 전체 정적 보안 분석"""
    root = workspace.resolve()
    if not root.is_dir():
        return {
            "status": "error",
            "report": None,
            "message": "검사 대상 폴더가 없습니다."
        }

    try:
        scan = subprocess.run(
            [
                "semgrep",
                "scan",
                "--config=p/security-audit",
                "--json",
                "--metrics=off",
                "--disable-version-check",
                "."
            ],
            cwd=root,
            capture_output=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace"
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "report": None,
            "message": "Semgrep 실행 시간 초과"
        }
    except OSError:
        return {
            "status": "error",
            "report": None,
            "message": "Semgrep을 실행할 수 없습니다."
        }

    try:
        report = json.loads(scan.stdout)
    except ValueError:
        return {
            "status": "error",
            "report": None,
            "message": "Semgrep JSON 결과 분석 실패"
        }

    if (
        not isinstance(report, dict)
        or not isinstance(report.get("results"), list)
    ):
        return {
            "status": "error",
            "report": None,
            "message": "올바른 Semgrep 결과가 없습니다."
        }

    scanned_files = report.get("paths", {}).get("scanned", [])
    errors = report.get("errors", [])

    if scan.returncode != 0 or errors:
        return {
            "status": "partial" if scanned_files else "error",
            "report": report,
            "message": (
                f"종료 코드: {scan.returncode}, "
                f"검사 오류: {len(errors)}건"
            )
        }

    if not scanned_files:
        return {
            "status": "not_run",
            "report": report,
            "message": "검사된 소스 코드가 없습니다."
        }

    return {
        "status": "completed",
        "report": report,
        "message": None
    }


def extract_findings(
    scan: SemgrepScanResult
) -> list[dict]:
    """정적 분석 결과에서 필요한 정보 추출"""
    report = scan["report"]

    if report is None:
        return []

    findings = []

    for result in report.get("results", []):
        extra = result.get("extra", {})
        metadata = extra.get("metadata", {})
        findings.append({
            "rule_id": result.get("check_id", ""),
            "file": result.get("path", ""),
            "start_line": result.get(
                "start", {}
            ).get("line"),
            "end_line": result.get(
                "end", {}
            ).get("line"),
            "severity": extra.get("severity", ""),
            "cwe": metadata.get("cwe", [])
        })

    return findings


def build_prompt(
    workspace: Path,
    checklist: TestChecklist,
    scan: SemgrepScanResult
) -> str:
    """정적 보안 검사 프롬프트 생성"""
    template = Template(PROMPT_PATH.read_text(encoding="utf-8"))
    findings = extract_findings(scan)

    return template.substitute(
        source_path=str(workspace.resolve()),
        checklist=checklist.model_dump_json(indent=2),
        scan_status=scan["status"],
        findings=json.dumps(
            findings,
            ensure_ascii=False,
            indent=2
        )
    )


def verify_static_evidence(
    results: TestResults,
    workspace: Path,
    scan: SemgrepScanResult
) -> TestResults:
    """소스 코드 및 Semgrep 검사 근거 대조"""
    root = workspace.resolve()
    findings = extract_findings(scan)
    cache = {}
    excluded_dirs = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "dist",
        "build"
    }

    def normalize(value: str) -> str:
        return " ".join(value.split())

    def resolve_source(source: str) -> Path | None:
        """저장소 내부의 일반 파일인지 확인"""
        try:
            path = (root / source).resolve()
            if not path.is_relative_to(root):
                return None
            relative = path.relative_to(root)
            if any(
                part.lower() in excluded_dirs
                for part in relative.parts
            ):
                return None
            if not path.is_file():
                return None
            if path.stat().st_size > 2_000_000:
                return None
            return path
        except (OSError, ValueError, RuntimeError):
            return None

    def static_matches(evidence) -> bool:
        """실제 소스 코드와 검사 근거 비교"""
        path = resolve_source(evidence.source)
        if path is None:
            return False

        try:
            if path not in cache:
                cache[path] = normalize(path.read_text(encoding="utf-8-sig"))
            quote = normalize(evidence.observation)

            if len(quote) < 8:
                print(f"[STATIC] 근거 문자열 길이 부족: {evidence.source}")
                return False

            if quote not in cache[path]:
                print(f"[STATIC] 코드 원문 불일치: {evidence.source}")
                return False

            return True
        except (OSError, UnicodeError):
            print(f"[STATIC] 파일 읽기 실패: {evidence.source}")
            return False

    def scanner_matches(evidence) -> bool:
        """Semgrep 결과에 해당 검사 근거가 존재하는지 확인"""
        path = resolve_source(evidence.source)
        if path is None:
            return False
        if evidence.tool != "semgrep":
            return False

        return any(
            resolve_source(finding["file"]) == path
            and finding["rule_id"] == evidence.observation.strip()
            for finding in findings
        )

    for result in results.results:
        if result.status == TestStatus.NOT_TESTED:
            continue
        static_ok = False
        scanner_ok = False
        invalid = False

        for evidence in result.evidence:
            if evidence.evidence_type == EvidenceType.STATIC:
                matched = static_matches(evidence)
                if not matched:
                    print(f"[STATIC 근거 불일치] {result.id} / {evidence.source}")
                static_ok |= matched
                invalid |= not matched
            elif evidence.evidence_type == EvidenceType.SCANNER:
                matched = scanner_matches(evidence)
                scanner_ok |= matched
                invalid |= not matched
            else:
                invalid = True

        # Semgrep 결과만으로 보안 문제를 확정하지 않는다.
        sufficient = static_ok

        print(f"[정적 근거 검증] {result.id}: evidence={len(result.evidence)}, static_ok={static_ok}, invalid={invalid}")

        if invalid or not sufficient:
            original_status = result.status.value
            result.status = TestStatus.NOT_TESTED
            result.note = (
                f"[검사 근거 확인 불가: "
                f"기존 판정 {original_status}] "
                f"{result.note}"
            )
            result.actual_result = f"[미검증 관찰 결과] {result.actual_result}"
            print(
                f"[근거 확인 불가 - NOT_TESTED] "
                f"{result.id}"
            )

    return results


def run_static_test(
    workspace: Path,
    scan_timeout: int = 300,
    agent_timeout: int = 1800
) -> TestResults:
    """전체 SAST 정적 보안 검사 실행"""
    source = workspace.resolve(strict=True)

    if not source.is_dir():
        raise ValueError("소스 코드 폴더가 필요합니다.")

    checklist = load_checklist(CHECKLIST_PATH)

    print("[SAST 정적 보안 검사 시작]")
    print(f"[검사항목] {len(checklist.items)}개")

    # 1. Semgrep 실행
    print("[Semgrep 정적 분석 실행]")

    scan = run_semgrep(
        workspace=source,
        timeout=scan_timeout
    )

    findings = extract_findings(scan)

    print(f"[Semgrep 상태] {scan['status']}")
    print(f"[Semgrep 발견 항목] {len(findings)}개")

    if scan["message"]:
        print(f"[Semgrep 안내] {scan['message']}")

    # 2. 프롬프트 생성
    prompt = build_prompt(
        workspace=source,
        checklist=checklist,
        scan=scan
    )

    # 3. Codex 정적 분석
    print("[Codex 소스 코드 분석 시작]")

    data = run_codex_with_approvals(
        prompt=prompt,
        output_schema=TestResults.model_json_schema(),
        cwd=source,
        timeout=agent_timeout,
        use_playwright=False
    )

    # 4. 검사 결과 형식 검증
    results = validate_results(
        data=data,
        checklist=checklist
    )

    # 5. 실제 검사 근거 확인
    results = verify_static_evidence(
        results=results,
        workspace=source,
        scan=scan
    )

    print(
        f"[SAST 정적 보안 검사 완료] "
        f"{len(results.results)}개"
    )

    return results