from typing import Literal, NotRequired, TypedDict


class QAInputArtifacts(TypedDict):
    repository_path: str
    tested_sha: str

class QAConstraints(TypedDict):
    timeout_seconds: int

class QAInput(TypedDict):
    run_id: int
    project_id: int
    task: Literal["pre_deploy_qa"]
    inputs: QAInputArtifacts
    constraints: QAConstraints

SecurityStatus = Literal["pass", "fail", "not_run", "error"]

class QAResult(TypedDict):
    tested_sha: str
    verified_feature_ids: list[str]
    defect_count: int
    issue_urls: list[str]
    security_status: SecurityStatus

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
