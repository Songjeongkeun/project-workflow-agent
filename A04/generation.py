import asyncio
import os
import re
import subprocess
import sys
import tarfile
import ast
import json
import xml.etree.ElementTree as ET

from tempfile import TemporaryDirectory, TemporaryFile
from collections import Counter, defaultdict
from pathlib import PurePosixPath, Path
from typing import Awaitable, Callable, TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.async_api import Page

if __package__:
    from .schemas import AcceptanceCriterion, TestPlanItem, TestDraft, TestPlan, TestStatus
else:
    from schemas import AcceptanceCriterion, TestPlanItem, TestDraft, TestPlan, TestStatus


def generate_test_draft(
    item: TestPlanItem,
    criterion: AcceptanceCriterion,
    tech_spec : str,
    repo_context: str,
    generate_code: Callable[[str], str],
    *,
    feature_behavior: str = ""
) -> TestDraft:
    """완료 조건과 구현을 바탕으로 테스트 한 건을 생성하고, Python 문법과 함수 이름·본문을 검사한다."""

    if item["ac_id"] != criterion["id"]:
        raise ValueError("테스트 계획과 완료 조건의 ID가 일치하지 않습니다.")

    prompt = f"""
다음 완료 조건을 검증하는 테스트 코드 한 건을 작성하세요.

검증할 동작: {criterion["condition"]}
테스트 방식: {item["method"]}
대상 파일: {item["test_file"]}
테스트 함수명: {item["test_name"]}

기술 명세:
{tech_spec}

관련 구현과 기존 테스트:
{repo_context}

기획서 기능 설명:
{feature_behavior}

지정된 함수명을 사용하고, 검증 결과를 확인하는 구문을 포함하세요.
마크다운 코드 블록 없이 테스트 코드만 반환하세요.
""".strip()

    code = generate_code(prompt).strip()
    if not code:
        raise ValueError(f"{item['test_name']}의 테스트 코드가 비어 있습니다.")

    tree = ast.parse(code, filename=item["test_file"])
    compile(tree, item["test_file"], "exec")

    matches = [
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == item["test_name"]
    ]

    if len(matches) != 1:
        raise ValueError(
            f"{item['test_name']} 함수가 파일 최상위에 정확히 한 번 있어야 합니다."
        )

    if all(
        isinstance(statement, ast.Pass)
        or (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
        )
        for statement in matches[0].body
    ):
        raise ValueError(f"{item['test_name']} 함수에 실행할 내용이 없습니다.")

    return {
        "ac_id": item["ac_id"],
        "test_file": item["test_file"],
        "test_name": item["test_name"],
        "code": code
    }


def generate_test_drafts(
    plan: TestPlan,
    criteria: list[AcceptanceCriterion],
    tech_spec: str,
    repo_context: str,
    generate_code: Callable[[str], str],
    *,
    feature_behaviors: dict[str, str] | None = None
) -> list[TestDraft]:
    """테스트 계획의 각 항목에 완료 조건과 기능 설명을 연결해 테스트 초안 목록을 만든다."""
    behavior_by_feature = feature_behaviors or {}
    criteria_by_id = {criterion["id"]: criterion for criterion in criteria}
    drafts: list[TestDraft] = []

    for item in plan["items"]:
        criterion = criteria_by_id[item["ac_id"]]
        draft = generate_test_draft(
            item=item,
            criterion=criterion,
            tech_spec=tech_spec,
            repo_context=repo_context,
            generate_code=generate_code,
            feature_behavior=behavior_by_feature.get(criterion["feature_id"], "")
        )
        drafts.append(draft)

    return drafts


def group_drafts_by_file(drafts: list[TestDraft]) -> dict[str, list[TestDraft]]:
    """같은 파일에 반영할 테스트 초안끼리 저장 대상 경로를 기준으로 묶는다."""
    drafts_by_file: dict[str, list[TestDraft]] = {}

    for draft in drafts:
        test_file = draft["test_file"]
        drafts_by_file.setdefault(test_file, []).append(draft)

    return drafts_by_file


def merge_test_file(
    existing_code: str,
    drafts: list[TestDraft],
    generate_code: Callable[[str], str]
) -> str:
    """테스트 초안을 기존 파일에 반영하고, 각 초안의 함수 정의가 병합 중 유지됐는지 검사한다."""
    if not drafts:
        return existing_code

    target_names = {draft["test_name"] for draft in drafts}
    if len(target_names) != len(drafts):
        raise ValueError("같은 파일에 이름이 중복된 테스트 초안이 있습니다.")

    drafts_json = json.dumps(drafts, ensure_ascii=False, indent=2)

    prompt = f"""
기존 Python 테스트 파일에 아래 초안을 모두 반영하세요.
기존 import, fixture, 헬퍼, 다른 테스트를 보존하세요.
초안와 이름이 같은 테스트 함수가 이미 있으면 해당 함수만 갱신하세요.
마크다운 코드 블록 없이 저장할 파일의 전체 코드만 반환하세요.
각 초안의 테스트 함수 본문, 인자, 데코레이터를 유지하세요. 필요한 import는 정리할 수 있습니다.

기존 파일 내용:
{existing_code}

반영할 초안:
{drafts_json}
""".strip()

    merged_code = generate_code(prompt).strip()
    merged_tree = ast.parse(merged_code)
    function_types = (ast.FunctionDef, ast.AsyncFunctionDef)

    merged_names = Counter(
        node.name for node in merged_tree.body if isinstance(node, function_types)
    )
    for name in target_names:
        if merged_names[name] != 1:
            raise ValueError(f"{name} 함수가 파일에 정확히 한 번 있어야 합니다.")

    compile(merged_tree, drafts[0]["test_file"], "exec")
    merged_functions = {
        node.name: node
        for node in merged_tree.body
        if isinstance(node, function_types) and node.name in target_names
    }

    for draft in drafts:
        name = draft["test_name"]
        draft_tree = ast.parse(draft["code"], filename=draft["test_file"])
        draft_functions = [
            node
            for node in draft_tree.body
            if isinstance(node, function_types) and node.name == name
        ]

        if len(draft_functions) != 1:
            raise ValueError(f"초안에 {name} 함수가 정확히 한 번 있어야 합니다.")

        if ast.dump(draft_functions[0]) != ast.dump(merged_functions[name]):
            raise ValueError(f"병합 중 {name} 함수가 변경됐습니다.")

    return merged_code + "\n"


async def call_workspace(client, name: str, arguments: dict) -> dict:
    """Workspace MCP 도구를 호출하고, 오류가 없는 구조화된 응답을 반환한다."""
    result = await client.call_tool(name, arguments)
    if result.is_error or not isinstance(result.structured_content, dict):
        raise RuntimeError(f"Workspace 호출에 실패했습니다. {name}")

    return result.structured_content


def check_existing_code(
    existing_code: str,
    merged_code: str,
    drafts: list[TestDraft]
) -> None:
    """교체 대상 테스트를 제외한 기존 최상위 문장이 병합 후에도 같은 순서로 남아 있는지 검사한다."""
    target_names = {draft["test_name"] for draft in drafts}
    function_types = (ast.FunctionDef, ast.AsyncFunctionDef)

    original_statements = [
        ast.dump(node)
        for node in ast.parse(existing_code).body
        if not (isinstance(node, function_types) and node.name in target_names)
    ]

    position = 0
    for node in ast.parse(merged_code).body:
        if position == len(original_statements):
            break
        if ast.dump(node) == original_statements[position]:
            position += 1

    if position != len(original_statements):
        raise ValueError(
            "병합 중 기존 코드가 삭제되거나 변경됐거나 순서가 바뀌었습니다."
        )


async def commit_test_drafts(
    client,
    candidate_sha: str,
    criteria: list[AcceptanceCriterion],
    drafts: list[TestDraft],
    generate_code: Callable[[str], str]
) -> str:
    """테스트 초안을 파일별로 병합해 Workspace에 기록하고, 검사에 사용할 커밋 SHA를 반환한다."""
    drafts_by_file = group_drafts_by_file(drafts)
    if not drafts_by_file: 
        return candidate_sha

    feature_by_ac = {
        criterion["id"]: criterion["feature_id"] for criterion in criteria
    }
    feature_ids = sorted({feature_by_ac[draft["ac_id"]] for draft in drafts})

    listing = await call_workspace(client, "list_files", {"directory": "."})
    existing_paths = set(listing["files"])

    if listing["truncated"] and drafts_by_file.keys() - existing_paths:
        raise RuntimeError("파일 목록이 잘려 일부 테스트 파일의 존재 여부를 확인할 수 없습니다.")

    updates: dict[str, str] = {}
    for path, file_drafts in drafts_by_file.items():
        old_code = ""
        if path in existing_paths:
            result = await call_workspace(client, "read_file", {"path": path})
            old_code = result["content"]

        merged_code = merge_test_file(old_code, file_drafts, generate_code)
        check_existing_code(old_code, merged_code, file_drafts)

        if merged_code != old_code:
            updates[path] = merged_code

    for path, content in updates.items():
        await call_workspace(client, "write_file", {"path": path, "content": content})

    if not updates:
        diff = await call_workspace(client, "git_diff", {})
        if not diff["diff"] and not diff["untracked"] and not diff["truncated"]:
            return candidate_sha

    result = await call_workspace(
        client,
        "git_commit",
        {
            "message": "Add or update A04 acceptance tests",
            "feature_ids": feature_ids,
            "paths": list(drafts_by_file)
        }
    )
    return result["sha"]


def run_candidate_tests(
        candidate_repo: Path,
        candidate_sha: str,
        timeout: int = 120
) -> tuple[dict, str | None]:
    """지정한 커밋을 임시 폴더에 풀어 로컬 pytest를 실행하고, 실행 정보와 JUnit XML을 반환한다."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", candidate_sha):
        raise ValueError("전체 Git 커밋 SHA가 필요합니다.")

    result = {
        "status": "execution_error",
        "sha": candidate_sha,
        "exit_code": None,
        "log": "",
        "report_path": None,
        "message": None
    }
    report_xml = None

    with TemporaryDirectory(prefix="a04-local-") as temp, TemporaryFile() as output:
        root = Path(temp)
        snapshot = root / "snapshot"
        snapshot.mkdir()
        report = root / "junit.xml"

        allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        env.update(
            TEMP=temp, TMP=temp, TMPDIR=temp,
            PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8",
            A04_REPORT_PATH=str(report)
        )

        try:
            with TemporaryFile() as archive:
                subprocess.run(
                    ["git", "-C", str(candidate_repo), "archive", "--format=tar", candidate_sha], env = {
                        **env,
                        "GIT_NO_REPLACE_OBJECTS": "1",
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": os.devnull
                    },
                    stdout=archive, stderr=output, check=True, timeout=30,
                )
                archive.seek(0)
                with tarfile.open(fileobj=archive, mode="r:") as tar:
                    tar.extractall(snapshot, filter="data")

            completed = subprocess.run(
                [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--junitxml={report}"],
                cwd=snapshot, env=env, stdout=output, stderr=subprocess.STDOUT,
                timeout=timeout, check=False
            )

            if report.is_file() and not report.is_symlink():
                with report.open("rb") as file:
                    data = file.read(2 * 1024 * 1024 + 1)
                if len(data) <= 2 * 1024 * 1024:
                    report_xml = data.decode("utf-8")

            result.update(status="exited", exit_code=completed.returncode)
        except subprocess.TimeoutExpired:
            result.update(status="timed_out", message="로컬 실행 시간이 초과되었습니다.")
        except (OSError, subprocess.CalledProcessError, tarfile.TarError, UnicodeError):
            result["message"] = "로컬 테스트 실행에 실패했습니다."

        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - 16 * 1024))
        result["log"] = output.read().decode("utf-8", errors="replace")

    return result, report_xml


async def execute_test_plan(
    client,
    candidate_sha: str,
    criteria: list[AcceptanceCriterion],
    plan: TestPlan,
    drafts: list[TestDraft],
    generate_code: Callable[[str], str],
    generate_analysis: Callable[[str], str],
    *,
    candidate_repo: Path
):
    """테스트를 커밋하고 실행한 뒤, 커밋 SHA와 실행 정보·조건별 결과·실패 분석을 반환한다."""
    test_commit_sha = await commit_test_drafts(
        client,
        candidate_sha,
        criteria,
        drafts,
        generate_code
    )
    run_result, report_xml = await asyncio.to_thread(
        run_candidate_tests, candidate_repo, test_commit_sha
    )
    try:
        results_by_ac = summarize_test_results(criteria, plan, report_xml)
    except ET.ParseError as error:
        run_result.update(
            status="execution_error",
            message=f"JUnit XML을 읽지 못했습니다. {error}"
        )
        report_xml = None
        results_by_ac = summarize_test_results(criteria, plan, report_xml)

    failure_analysis = analyze_test_failures(
        criteria, plan, results_by_ac, run_result, report_xml, generate_analysis
    )

    execution_result = {**run_result, "report_xml": report_xml}
    return test_commit_sha, execution_result, results_by_ac, failure_analysis


def summarize_test_results(
    criteria: list[AcceptanceCriterion],
    plan: TestPlan,
    report_xml: str | None
) -> dict[str, TestStatus]:
    """JUnit XML에 기록된 테스트를 계획과 대조해 완료 조건별 통과·실패·미실행 상태를 만든다."""
    observed: dict[tuple[str, str], list[TestStatus]] = defaultdict(list)

    if report_xml:
        root = ET.fromstring(report_xml)
        for case in root.iter("testcase"):
            module = case.get("classname", "")
            name = case.get("name", "").partition("[")[0]

            status: TestStatus = "pass"
            if case.find("failure") is not None or case.find("error") is not None:
                status = "fail"
            elif case.find("skipped") is not None:
                status = "not_run"

            observed[module, name].append(status)

    by_ac: dict[str, list[TestStatus]] = {
        criterion["id"]: [] for criterion in criteria
    }

    for item in plan["items"]:
        module = ".".join(PurePosixPath(item["test_file"]).with_suffix("").parts)
        key = (module, item["test_name"])
        by_ac[item["ac_id"]].extend(observed.get(key, ["not_run"]))

    results: dict[str, TestStatus] = {}
    for ac_id, statuses in by_ac.items():
        if "fail" in statuses:
            results[ac_id] = "fail"
        elif statuses and all (status == "pass" for status in statuses):
            results[ac_id] = "pass"
        else:
            results[ac_id] = "not_run"

    return results


def analyze_test_failures(
    criteria: list[AcceptanceCriterion],
    plan: TestPlan,
    results_by_ac: dict[str, TestStatus],
    run_result: dict,
    report_xml: str | None,
    generate_analysis: Callable[[str], str]
) -> dict[str, object] | None:
    """실패한 완료 조건과 pytest 실행 로그를 모아 A03가 확인할 실패 분석을 작성한다."""
    failed_ac_ids = {
        ac_id for ac_id, status in results_by_ac.items() if status == "fail"
    }
    execution_failed = (
        run_result["status"] != "exited"
        or run_result["exit_code"] != 0
    )

    if not failed_ac_ids and not execution_failed:
        return None

    errors_by_test: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    if report_xml:
        for case in ET.fromstring(report_xml).iter("testcase"):
            module = case.get("classname", "")
            full_name = case.get("name", "")
            function_name = full_name.partition("[")[0]

            for error in case:
                if error.tag in ("failure", "error"):
                    errors_by_test[module, function_name].append({
                        "case": full_name,
                        "message": error.get("message", ""),
                        "details": (error.text or "").strip()
                    })

    condition_by_id = {criterion["id"]: criterion["condition"] for criterion in criteria}
    failed_tests: list[dict[str, object]] = []

    for item in plan["items"]:
        ac_id = item["ac_id"]
        if ac_id not in failed_ac_ids:
            continue

        module = ".".join(PurePosixPath(item["test_file"]).with_suffix("").parts)
        errors = errors_by_test.get((module, item["test_name"]))
        if errors:
            failed_tests.append({
                "ac_id": ac_id,
                "condition": condition_by_id[ac_id],
                "test_file": item["test_file"],
                "test_name": item["test_name"],
                "errors": errors
            })

    evidence = {
        "sha": run_result["sha"],
        "status": run_result["status"],
        "exit_code": run_result["exit_code"],
        "message": run_result["message"],
        "failed_ac_ids": sorted(failed_ac_ids),
        "failed_tests": failed_tests,
        "log": run_result["log"]
    }
    prompt = (
        "A03가 확인할 수 있도록 테스트 실패를 정리하세요."
        "실제 오류 메세지와 가능한 원인을 구분하고,"
        "근거가 부족하면 추가 확인 항목을 적으세요 \n\n"
        + json.dumps(evidence, ensure_ascii=False, indent=2)
    )

    return {**evidence, "analysis": generate_analysis(prompt).strip()}


async def run_post_deploy_checks(
    run_id: int,
    deployed_url: str,
    deployed_sha: str,
    criteria: list[AcceptanceCriterion],
    checks: dict[str, Callable[["Page", str], Awaitable[None]]],
) -> dict[str, object]:
    """배포 URL에서 등록된 필수 조건 검사를 실행하고, 배포 SHA와 조건별 결과·오류를 반환한다."""
    url = urlsplit(deployed_url)
    if url.scheme not in {"http", "https"} or not url.hostname:
        raise ValueError("배포 URL은 호스트가 포함된 HTTP 또는 HTTPS 주소여야 합니다.")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", deployed_sha):
        raise ValueError("배포 SHA는 Git 커밋의 전체 SHA여야 합니다.")

    results_by_ac: dict[str, TestStatus] = {}
    errors_by_ac: dict[str, str] = {}
    runnable_checks: dict[str, Callable[["Page", str], Awaitable[None]]] = {}

    for criterion in criteria:
        if not criterion["required"]:
            continue

        ac_id = criterion["id"]
        results_by_ac[ac_id] = "not_run"
        if criterion["origin"] == "미정":
            errors_by_ac[ac_id] = "완료 조건이 확정되지 않았습니다."
        elif ac_id not in checks:
            errors_by_ac[ac_id] = "등록된 배포 검사가 없습니다."
        else:
            runnable_checks[ac_id] = checks[ac_id]

    result = {
        "run_id": run_id,
        "deployed_url": deployed_url,
        "deployed_sha": deployed_sha,
        "results_by_ac": results_by_ac,
        "errors_by_ac": errors_by_ac,
    }
    if not runnable_checks:
        return result

    try:
        from playwright.async_api import Error as PlaywrightError, async_playwright
    except ModuleNotFoundError as error:
        if error.name != "playwright":
            raise
        for ac_id in runnable_checks:
            errors_by_ac[ac_id] = "Playwright 패키지가 설치되어 있지 않습니다."
        return result

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                for ac_id, check in runnable_checks.items():
                    context = await browser.new_context()
                    try:
                        page = await context.new_page()
                        try:
                            await check(page, deployed_url)
                        except (AssertionError, PlaywrightError) as error:
                            results_by_ac[ac_id] = "fail"
                            errors_by_ac[ac_id] = str(error) or type(error).__name__
                        else:
                            results_by_ac[ac_id] = "pass"
                    finally:
                        await context.close()
            finally:
                await browser.close()
    except PlaywrightError as error:
        for ac_id in runnable_checks:
            if results_by_ac[ac_id] == "not_run":
                errors_by_ac[ac_id] = f"브라우저 실행 오류: {error}"

    return result

async def check_employee_login(
        page: "Page", deployed_url: str, *, email: str, password: str
) -> None:
    """테스트 계정으로 배포된 서비스에 로그인하고, 로그아웃 버튼이 표시되는지 확인한다."""
    from playwright.async_api import Error as PlaywrightError, expect

    await page.goto(f"{deployed_url.rstrip('/')}/login")

    try:
        await page.get_by_label("이메일", exact=True).fill(email)
        await page.get_by_label("비밀번호", exact=True).fill(password)
        await page.get_by_role("button", name="로그인", exact=True).click()
    except PlaywrightError:
        raise AssertionError("로그인 폼을 입력하거나 제출하지 못했습니다.") from None

    await expect(
        page.get_by_role("button", name="로그아웃", exact=True)
    ).to_be_visible()
