"""
의존성 취약점 검사 및 이슈 초안 생성
"""
import os
import json
import subprocess

from pathlib import Path
from typing import TypedDict
from qa_contract import SecurityStatus
from schemas import (
    TestStatus,
    EvidenceType,
    TestEvidence,
    TestItem,
    TestChecklist,
    TestResult,
    TestResults,
    load_checklist,
    validate_results
)

BASE_DIR = Path(__file__).resolve().parent

CHECKLIST_PATH = (BASE_DIR / "checklists" / "sca_checklist.json")

DEPENDENCY_FILES = {
    # Python
    "requirements.txt", "pyproject.toml", "Pipfile", "Pipfile.lock",
    "poetry.lock", "pdm.lock", "uv.lock", "pylock.toml", "setup.py", "setup.cfg",
    # JavaScript / TypeScript
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock",
    # Java / Kotlin
    "pom.xml", "build.gradle", "build.gradle.kts", "gradle.lockfile",
    "buildscript-gradle.lockfile", "verification-metadata.xml",
    # 기타 언어
    "go.mod", "go.sum", "Cargo.toml", "Cargo.lock",
    "composer.json", "composer.lock", "Gemfile", "Gemfile.lock",
    "pubspec.yaml", "pubspec.lock", "conan.lock", "conanfile.txt",
    "mix.exs", "mix.lock", "renv.lock", "packages.config",
    "packages.lock.json", "cabal.project.freeze", "stack.yaml.lock"
}

EXCLUDED_DIRS = {
    ".git", ".venv", "venv", "node_modules",
    "__pycache__", "dist", "build", "vendor"
}

class OSVScanResult(TypedDict):
    status: SecurityStatus
    report: dict[str, object] | None
    message: str | None

class IssueDraft(TypedDict):
    title: str
    body: str


def discover_dependency_files(workspace: Path) -> list[str]:
    """프로젝트 내 의존성 파일 후보 탐색"""
    files = []
    for root, dirs, names in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]

        for name in names:
            path = Path(root) / name
            if path.is_symlink() or not path.is_file():
                continue
            if name in DEPENDENCY_FILES or name.endswith((".csproj", ".deps.json")):
                files.append(path.relative_to(workspace).as_posix())

    return sorted(files)


def relative_source_path(source: str, workspace: Path) -> str:
    """OSV 검사 파일 경로를 저장소 기준 상대 경로로 변환"""
    if not source:
        return ""
    root = workspace.resolve()
    path = Path(source)
    try:
        return (root / path).resolve().relative_to(root).as_posix()
    except (ValueError, OSError):
        return ""


def classify_dependency(package: dict, workspace: Path) -> str:
    """npm 잠금 파일을 기반으로 직접·간접 의존성 분류"""
    if package["ecosystem"] != "npm":
        return "unknown"
    if Path(package["file"]).name != "package-lock.json":
        return "unknown"

    path = workspace / package["file"]

    try:
        lock = json.loads(path.read_text(encoding="utf-8-sig"))
        entries = lock.get("packages", {})
        if "" not in entries:
            return "unknown"

        root = entries[""]
        declared = set()

        for field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            declared.update(root.get(field, {}))

        name = package["name"]
        version = package["version"]
        direct_path = f"node_modules/{name}"
        matches = []

        for key, value in entries.items():
            if key != direct_path and not key.endswith(f"/node_modules/{name}"):
                continue
            if value.get("version") != version:
                continue
            kind = "direct" if key == direct_path and name in declared else "transitive"
            matches.append(kind)
        if matches and len(set(matches)) == 1:
            return matches[0]
    except (OSError, ValueError, AttributeError, TypeError):
        pass

    return "unknown"


def classify_component(source: str) -> str:
    """의존성 파일 경로를 기반으로 구성요소 후보 분류"""
    parts = {part.lower() for part in Path(source).parts[:-1]}
    frontend = bool(parts & {"frontend", "client", "web", "ui"})
    backend = bool(parts & {"backend", "server", "api"})

    if frontend and not backend:
        return "frontend"
    if backend and not frontend:
        return "backend"

    return "unknown"


def find_unscanned_files(discovered: list[str], scanned: list[str]) -> list[str]:
    """검사 결과에 대응되는 파일이 없는 의존성 후보 확인"""
    alternatives = {
        "package.json": {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock"},
        "pyproject.toml": {"poetry.lock", "pdm.lock", "uv.lock", "pylock.toml"},
        "Pipfile": {"Pipfile.lock"},
        "Cargo.toml": {"Cargo.lock"},
        "composer.json": {"composer.lock"},
        "Gemfile": {"Gemfile.lock"},
        "pubspec.yaml": {"pubspec.lock"},
        "mix.exs": {"mix.lock"},
        "go.sum": {"go.mod"}
    }

    scanned_set = set(scanned)
    missing = []

    for source in discovered:
        if source in scanned_set:
            continue

        path = Path(source)
        related = alternatives.get(path.name, set())

        if any((path.parent / name).as_posix() in scanned_set for name in related):
            continue

        missing.append(source)

    return missing


def evaluate_package_group(packages: list[dict], label: str, incomplete: bool) -> tuple:
    """분류된 패키지 그룹의 취약점 판정"""
    vulnerable = [p for p in packages if p["vulnerabilities"]]
    if vulnerable:
        lines = []
        for package in vulnerable:
            ids = [v.get("id", "") for v in package["vulnerabilities"]]
            lines.append(f"{package['name']} {package['version']} ({', '.join(ids)})")
        return TestStatus.FAIL, "\n".join(sorted(set(lines))), f"{label}에서 취약점 발견"
    if not packages:
        return TestStatus.NOT_TESTED, "분류 가능한 패키지 기록 없음", "의존성 분류 근거 부족"
    if incomplete:
        return TestStatus.NOT_TESTED, f"분류된 패키지 {len(packages)}개에서 취약점 미발견", "전체 분류 및 검사 범위 확인 불가"

    return TestStatus.PASS, f"분류된 패키지 {len(packages)}개에서 취약점 미발견", "확인된 검사 범위 기준"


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
    """QA 작업 폴더 안의 잠금 파일 하나를 OSV-Scanner로 검사"""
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


def run_project_osv_scan(
    workspace: Path,
    *,
    timeout_seconds: int = 300
) -> OSVScanResult:
    """프로젝트 전체 의존성 취약점 검사"""
    root = workspace.resolve()

    if not root.is_dir():
        return _result(
            "error",
            "검사 대상 프로젝트 폴더가 없습니다."
        )

    try:
        scan = subprocess.run(
            [
                "osv-scanner",
                "scan",
                "source",
                "--recursive",
                "--format=json",
                "--all-packages",
                "."
            ],
            cwd=root,
            capture_output=True,
            timeout=timeout_seconds
        )
    except subprocess.TimeoutExpired:
        return _result(
            "error",
            "OSV-Scanner 실행 시간이 초과됐습니다."
        )
    except OSError:
        return _result(
            "error",
            "OSV-Scanner를 시작할 수 없습니다."
        )

    if scan.returncode == 128:
        return _result(
            "not_run",
            "검사 가능한 의존성 패키지를 찾지 못했습니다."
        )

    if scan.returncode not in (0, 1):
        return _result(
            "error",
            f"OSV-Scanner 실행 오류 "
            f"(종료 코드 {scan.returncode})"
        )

    try:
        report = json.loads(scan.stdout)
    except ValueError:
        return _result(
            "error",
            "OSV-Scanner 결과를 JSON으로 읽을 수 없습니다."
        )

    results = (
        report.get("results")
        if isinstance(report, dict)
        else None
    )

    if not isinstance(results, list):
        return _result(
            "error",
            "올바른 검사 결과가 없습니다."
        )

    has_packages = any(
        isinstance(source, dict)
        and isinstance(source.get("packages"), list)
        and source["packages"]
        for source in results
    )

    if not has_packages:
        return _result(
            "error",
            "실제로 검사한 패키지 기록이 없습니다."
        )

    if scan.returncode == 1:
        return _result(
            "fail",
            "알려진 취약성이 있는 의존성을 발견했습니다.",
            report=report
        )

    return _result(
        "pass",
        report=report
    )


def extract_packages(scan: OSVScanResult, workspace: Path) -> list[dict]:
    """OSV 검사 결과에서 전체 패키지 정보 추출"""
    report = scan["report"] or {}
    packages = []

    for source in report.get("results", []):
        source_path = relative_source_path(
            source.get("source", {}).get("path", ""), workspace
        )

        for entry in source.get("packages", []):
            package = entry.get("package", {})
            packages.append({
                "file": source_path,
                "ecosystem": package.get("ecosystem", ""),
                "name": package.get("name", ""),
                "version": package.get("version") or package.get("commit") or "",
                "vulnerabilities": entry.get("vulnerabilities") or []
            })

    return packages


def extract_vulnerabilities(scan: OSVScanResult, workspace: Path) -> list[dict]:
    """OSV 검사 결과에서 취약 패키지 정보 추출"""
    report = scan["report"] or {}
    vulnerabilities = []

    for source in report.get("results", []):
        source_path = relative_source_path(
            source.get("source", {}).get("path", ""), workspace
        )
        for entry in source.get("packages", []):
            package = entry.get("package", {})

            for advisory_ids in sorted(_advisory_groups(entry)):
                vulnerabilities.append({
                    "file": source_path,
                    "ecosystem": package.get("ecosystem", ""),
                    "package": package.get("name", ""),
                    "version": package.get("version") or package.get("commit") or "",
                    "vulnerability_ids": list(advisory_ids)
                })

    return vulnerabilities


def create_sca_result(
    item: TestItem,
    input_action: str,
    expected_result: str,
    actual_result: str,
    status: TestStatus,
    note: str = "-",
    evidence: list[TestEvidence] | None = None
) -> TestResult:
    """개별 SCA 검사 결과 생성"""
    return TestResult(
        id=item.id,
        test_name=item.test_name,
        input_action=input_action,
        expected_result=expected_result,
        actual_result=actual_result,
        status=status,
        note=note,
        evidence=evidence or []
    )


def create_sca_evidence(
    source: str,
    observation: str
) -> TestEvidence:
    """OSV 검사 근거 생성"""
    return TestEvidence(
        evidence_type=EvidenceType.SCANNER,
        tool="osv-scanner",
        source=source,
        observation=observation
    )


def format_vulnerabilities(vulnerabilities: list[dict]) -> str:
    """취약점 정보를 보고서용 문자열로 변환"""
    if not vulnerabilities:
        return "알려진 취약점 미발견"

    lines = set()

    for item in vulnerabilities:
        vulnerability_ids = ", ".join(item["vulnerability_ids"])
        lines.add(
            f"{item['ecosystem']}/"
            f"{item['package']} "
            f"{item['version']} "
            f"({vulnerability_ids})"
        )

    return "\n".join(sorted(lines))


def build_sca_results(scan: OSVScanResult, checklist: TestChecklist, workspace: Path) -> TestResults:
    """OSV 검사 결과를 체크리스트별 결과로 변환"""
    packages = extract_packages(scan, workspace)
    vulnerabilities = extract_vulnerabilities(scan, workspace)
    discovered = discover_dependency_files(workspace)

    source_files = sorted({p["file"] for p in packages if p["file"]})
    source_text = "\n".join(source_files) or "OSV-Scanner JSON 결과"
    missing_files = find_unscanned_files(discovered, source_files)

    for package in packages:
        package["dependency_type"] = classify_dependency(package, workspace)
        package["component"] = classify_component(package["file"])

    incomplete_scope = bool(missing_files) or not all(p["file"] for p in packages)

    groups = {
        "SCA-01-03": ("dependency_type", "direct", "직접 의존성"),
        "SCA-01-04": ("dependency_type", "transitive", "간접 의존성"),
        "SCA-01-05": ("component", "frontend", "프론트엔드 의존성"),
        "SCA-01-06": ("component", "backend", "백엔드 의존성")
    }

    results = []

    for item in checklist.items:
        status = TestStatus.NOT_TESTED
        actual = "검사 근거 부족"
        expected = item.description
        note = "-"
        evidence = []

        if scan["status"] in ("error", "not_run"):
            actual = scan["message"] or "의존성 검사 미수행"
            note = f"검사 도구 상태: {scan['status']}"

        elif item.id == "SCA-01-01":
            expected = "의존성 파일 식별 가능"
            actual = "\n".join(discovered) or "의존성 파일 후보 없음"
            if discovered:
                status = TestStatus.PASS
                evidence.append(create_sca_evidence(source_text, actual))

        elif item.id == "SCA-01-02":
            expected = "검사된 패키지의 버전 식별 가능"
            missing_versions = [p for p in packages if not p["version"]]
            if packages and not missing_versions:
                status = TestStatus.PASS
                actual = f"패키지 기록 {len(packages)}개의 버전 또는 커밋 확인"
            else:
                actual = f"버전 미확인 패키지 {len(missing_versions)}개"
                note = "패키지 버전 식별 불완전"
            evidence.append(create_sca_evidence(source_text, actual))

        elif item.id in groups:
            field, value, label = groups[item.id]
            selected = [p for p in packages if p[field] == value]
            incomplete = incomplete_scope or any(p[field] == "unknown" for p in packages)

            status, actual, note = evaluate_package_group(selected, label, incomplete)

            if field == "component":
                note += " / 폴더 경로 기반 후보 분류"

                # 경로명만으로 구성요소 전체의 검사 완료를 확정하지 않는다.
                if status == TestStatus.PASS:
                    status = TestStatus.NOT_TESTED

            if selected:
                paths = sorted({p["file"] for p in selected if p["file"]})
                evidence.append(create_sca_evidence("\n".join(paths) or source_text, actual))

        elif item.id == "SCA-01-07":
            expected = "알려진 악성 패키지 미발견"
            malicious = [
                v for v in vulnerabilities
                if any(i.startswith("MAL-") for i in v["vulnerability_ids"])
            ]

            if malicious:
                status = TestStatus.FAIL
                actual = format_vulnerabilities(malicious)
                evidence.append(create_sca_evidence(source_text, actual))
            else:
                actual = "MAL 식별자 미발견"
                note = "악성 패키지 검사 범위 확인 불가"

        elif item.id == "SCA-01-08":
            expected = "필요한 의존성 검사 누락 없음"
            actual = f"발견 파일 {len(discovered)}개 / 검사 소스 {len(source_files)}개"

            if missing_files:
                actual += "\n미검사 파일 후보:\n" + "\n".join(missing_files)
                note = "잠금 파일 및 지원 형식 확인 필요"
            else:
                note = "탐색한 파일 기준 누락 미발견. 전체 의존성 검사 범위는 미확정"

            evidence.append(create_sca_evidence(source_text, actual))

        elif item.id == "SCA-01-09":
            expected = "알려진 의존성 취약점 미발견"

            if vulnerabilities:
                status = TestStatus.FAIL
                actual = format_vulnerabilities(vulnerabilities)
            elif scan["status"] == "pass" and packages:
                status = TestStatus.PASS
                actual = "검사된 패키지에서 알려진 취약점 미발견"

            note = "OSV-Scanner가 실제 검사한 범위 기준"
            evidence.append(create_sca_evidence(source_text, actual))

        results.append(create_sca_result(
            item=item,
            input_action="의존성 파일 및 OSV-Scanner 검사 결과 분석",
            expected_result=expected,
            actual_result=actual,
            status=status,
            note=note,
            evidence=evidence
        ))

    return validate_results({
        "results": [r.model_dump(mode="json") for r in results]
    }, checklist)


def run_sca_test(
    workspace: Path,
    timeout: int = 300
) -> TestResults:
    """전체 SCA 의존성 검사 실행"""
    checklist = load_checklist(CHECKLIST_PATH)

    print("[SCA 의존성 검사 시작]")
    print(f"[검사항목] {len(checklist.items)}개")

    scan = run_project_osv_scan(
        workspace=workspace,
        timeout_seconds=timeout
    )

    print(
        f"[OSV-Scanner 실행 결과] "
        f"{scan['status']}"
    )

    results = build_sca_results(
        scan=scan,
        checklist=checklist,
        workspace=workspace
    )

    print("[SCA 의존성 검사 종료]")
    return results