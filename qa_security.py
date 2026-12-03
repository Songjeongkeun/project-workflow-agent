import json
import subprocess

from pathlib import Path
from typing import TypedDict
from qa_contract import SecurityStatus


class OSVScanResult(TypedDict):
    status: SecurityStatus
    report: dict[str, object] | None
    message: str | None

class IssueDraft(TypedDict):
    title: str
    body: str


def _result(
    status: SecurityStatus,
    message: str | None = None,
    *,
    report: dict[str, object] | None = None
) -> OSVScanResult:
    """검사 상태와 선택적인 메시지 및 원본 보고서를 공통 결과 형식으로 반환한다."""
    return{"status": status, "report": report, "message": message}


def run_osv_scan(
    workspace: Path,
    lockfile: str | None,
    *,
    timeout_seconds: int
) -> OSVScanResult:
    """QA 작업 폴더 안의 잠금 파일 하나를 OSV-Scanner로 검사한다.

    timeout_seconds는 외부 명령의 실행 시간 한도다. 패키지 검사 결과에 따라
    pass 또는 fail을 반환하며, 검사 대상이 없으면 not_run을 반환한다.
    실행이나 보고서 처리에 문제가 있으면 원인을 메시지에 담아 error를 반환한다.
    """
    if lockfile is None:
        return _result("not_run", "검사할 의존성 잠금 파일이 지정되지 않았습니다.")

    root = workspace.resolve()
    package_file = (root / lockfile).resolve()
    if not package_file.is_relative_to(root) or not package_file.is_file():
        return _result("error", "QA 작업 폴더에 지정한 잠금 파일이 없습니다.")

    relative_path = package_file.relative_to(root).as_posix()
    try:
        scan = subprocess.run(
            [
                "osv-scanner", "scan", "source",
                "--format=json", "--all-packages",
                f"--lockfile=:{relative_path}"
            ],
            cwd=root,
            capture_output=True,
            timeout=timeout_seconds
        )
    except subprocess.TimeoutExpired:
        return _result("error", "OSV-Scanner 실행 시간이 초과됐습니다.")
    except OSError:
        return _result("error", "OSV-Scanner를 시작할 수 없습니다.")

    if scan.returncode == 128:
        return _result("not_run", "OSV-Scanner가 검사할 패키지를 찾지 못했습니다.")
    if scan.returncode not in (0, 1):
        return _result("error", f"OSV-Scanner 실행 오류 (종료 코드 {scan.returncode})")

    try:
        report = json.loads(scan.stdout)
    except ValueError:
        return _result("error", "OSV-Scanner 출력을 JSON으로 읽을 수 없습니다.")

    results = report.get("results") if isinstance(report, dict) else None
    if not isinstance(results, list) or not any(
        isinstance(source, dict)
        and isinstance(source.get("packages"), list)
        and source["packages"]
        for source in results
    ):
        return _result("error", "OSV-Scanner 결과에 검사한 패키지 기록이 없습니다.")

    if scan.returncode == 1:
        return _result("fail", "알려진 취약성이 있는 의존성을 발견했습니다.", report=report)

    return _result("pass", report=report)


def _advisory_groups(entry: dict) -> set[tuple[str, ...]]:
    """패키지의 취약점 ID를 OSV 별칭 그룹으로 묶어 반환한다.

    OSV가 그룹에 넣지 않은 ID는 각각 단독 그룹으로 보존한다.
    """
    advisory_ids = {item["id"] for item in entry.get("vulnerabilities") or []}
    groups = {
        tuple(sorted(advisory_ids.intersection(group["ids"])))
        for group in entry.get("groups") or []
    }
    groups.discard(())

    grouped_ids = {advisory_id for group in groups for advisory_id in group}
    groups.update((advisory_id,) for advisory_id in advisory_ids - grouped_ids)
    return groups


def build_osv_issue_drafts(
    scan: OSVScanResult,
    *,
    tested_sha: str,
    lockfile: str
) -> list[IssueDraft]:
    """OSV가 발견한 취약 의존성을 제목과 본문이 있는 이슈 초안으로 변환한다.

    같은 패키지 버전의 취약점 별칭은 한 초안으로 묶고, 검증 SHA와
    잠금 파일의 저장소 기준 상대 경로를 본문에 남긴다.
    상태가 fail인 경우에 초안을 만들며, 보고서에서 취약점 정보를 읽을 수 없으면
    ValueError를 발생시킨다. 그 외 검사 상태에는 빈 목록을 반환한다.
    """
    if scan["status"] != "fail":
        return []

    path = Path(lockfile)
    if path.anchor or ".." in path.parts or path == Path("."):
        raise ValueError("잠금 파일은 후보 저장소 기준 상대 경로로 지정하세요.")

    report = scan["report"]
    sources = report.get("results") if report is not None else None
    if not isinstance(sources, list):
        raise ValueError("실패한 OSV 검사에서 결과 목록을 찾을 수 없습니다.")

    drafts: dict[tuple[str, str, str, tuple[str, ...]], IssueDraft] = {}
    try:
        for source in sources:
            for entry in source["packages"]:
                groups = _advisory_groups(entry)
                if not groups:
                    continue

                package = entry["package"]
                name = package["name"]
                ecosystem = package["ecosystem"]
                version = package.get("version") or package["commit"]

                for advisory_ids in sorted(groups):
                    key = (ecosystem, name, version, advisory_ids)
                    ids = ", ".join(advisory_ids)
                    drafts[key] = {
                        "title": f"[QA][SCA] {ecosystem}/{name} {version} ({advisory_ids[0]})",
                        "body": (
                            "OSV-Scanner가 잠금 파일에 기록된 버전에서 "
                            "알려진 취약성을 확인했습니다. \n\n"
                            f"- 검증 커밋: `{tested_sha}`\n"
                            f"- 잠금 파일: `{path.as_posix()}`\n"
                            f"- 패키지: `{ecosystem}/{name}`\n"
                            f"- 버전: `{version}`\n"
                            f"- 취약점 ID: `{ids}`\n\n"
                            "공개 권고문에서 수정 버전을 확인하고 잠금 파일을 "
                            "갱신한 뒤 새 커밋으로 다시 검사합니다.\n"
                        )
                    }
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(
            "OSV 검사 결과에서 패키디 또는 취약점 정보를 읽을 수 없습니다."
        ) from error

    if not drafts:
        raise ValueError("OSV 검사가 실패했지만 이슈로 변환할 취약점 정보가 없습니다.")

    return list(drafts.values())
