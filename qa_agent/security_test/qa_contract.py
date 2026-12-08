"""
QA 에이전트의 입력, 출력 데이터 형식 정의
"""
from typing import Literal, NotRequired, TypedDict
from schemas import SecurityTestResults, TestStatus

class QAInputArtifacts(TypedDict):
    """QA 입력 데이터 정의"""
    repository_path: str # 개발이 완료된 프로그램의 로컬 Git 저장소 경로
    tested_sha: str # 검사할 Git 커밋의 고유 식별 값

class QAConstraints(TypedDict):
    timeout_seconds: int

class QAInput(TypedDict):
    run_id: int
    project_id: int
    task: Literal["pre_deploy_qa"]
    inputs: QAInputArtifacts
    constraints: QAConstraints

# 보안 검사 결과 상태 정의
# PASS: 검사 통과, FAIL: 취약점 발견, 
# NOT_RUN: 검사 대상이 없거나 검사 수행 못함, ERROR: 도구 실행이나 결과 처리 중 오류 발생
SecurityStatus = Literal["pass", "fail", "not_run", "error"]

class QAResult(TypedDict):
    """QA 출력 데이터 정의"""
    tested_sha: str # 실제 검사한 커밋
    verified_feature_ids: list[str] # 검증한 기능 ID 목록
    defect_count: int # 발견된 결함 개수
    issue_urls: list[str] # 생성한 GitHub Issue 주소 목록
    security_status: SecurityStatus # 전체 보안 검사 결과

class QAOutput(TypedDict):
    status: Literal["completed", "needs_input", "failed"]
    outputs: QAResult | None
    summary: str
    error: NotRequired[str]

def can_open_g4(
    tested_sha: str | None,
    required_feature_ids: set[str],
    qa: QAOutput,
) -> bool:
    """현재 커밋의 QA 결과로 G4 승인 요청을 열 수 있는지 확인한다.

    A04가 검사한 SHA와 QA 결과의 SHA가 일치해야 한다. 출시 대상 기능이
    모두 검증됐고, 결함이 0건이며, 필수 보안 검사를 통과한 경우에 True를 반환한다.
    """
    result = qa["outputs"]
    return (
        bool(tested_sha)
        and qa["status"] == "completed"
        and result is not None
        and result["tested_sha"] == tested_sha
        and result["defect_count"] == 0
        and result.get("security_status") == "pass"
        and required_feature_ids.issubset(result["verified_feature_ids"])
    )

class SecurityInputArtifacts(TypedDict):
    program_name: str
    repo_url: str
    target_url: str
    tested_sha: str


class SecurityConstraints(TypedDict):
    git_timeout: int
    scan_timeout: int
    agent_timeout: int


class SecurityQAInput(TypedDict):
    inputs: SecurityInputArtifacts
    constraints: SecurityConstraints


def get_security_status(results: SecurityTestResults) -> SecurityStatus:
    """전체 보안 검사 결과 상태 반환"""
    all_results = (
        results.sca_results.results
        + results.static_results.results
        + results.dynamic_results.results
    )

    statuses = {result.status for result in all_results}

    if TestStatus.FAIL in statuses:
        return "fail"
    if TestStatus.NOT_TESTED in statuses:
        return "not_run"
    if TestStatus.PASS in statuses:
        return "pass"

    return "not_run"