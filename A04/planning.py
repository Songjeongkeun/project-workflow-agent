import json
import os
import asyncio
import sys

from pathlib import Path, PurePosixPath
from typing import Callable, cast

if __package__:
    from .generation import generate_test_draft, call_workspace, generate_test_drafts, generate_new_test_file, execute_test_plan
    from .schemas import AcceptanceCriterion, TestPlan, TestPlanItem, parse_acceptance_criteria
else:
    from generation import generate_test_draft, call_workspace, generate_test_drafts, generate_new_test_file, execute_test_plan
    from schemas import AcceptanceCriterion, TestPlan, TestPlanItem, parse_acceptance_criteria

A04_DIR = Path(__file__).resolve().parent

# 사용할 제공자를 anthropic, openai, google_genai 중 선택하세요.
MODEL_PROVIDER = "google_genai"
MODEL_ENV_VARS = {
    "anthropic": ("ANTHROPIC_MODEL", "ANTHROPIC_API_KEY"),
    "openai": ("OPENAI_MODEL", "OPENAI_API_KEY"),
    "google_genai": ("GOOGLE_MODEL", "GOOGLE_API_KEY"),
}

SMOKE_DIR = Path(r"C:\Users\SHJ\Documents\Codex\A04-local-smoke-wesh3toi")

# WORKSPACE_AC_ID:str | None = "AC-001-01"
WORKSPACE_AC_ID:str | None = None

# CRITERIA_PATH = SMOKE_DIR / "requirements.json"
# TECH_SPEC_PATH = None
# DRAFT_AC_ID = "AC-001-01"
# DRAFT_CONTEXT_PATHS: tuple[Path, ...] = ()

# CANDIDATE_REPO = SMOKE_DIR / "candidate"
# CANDIDATE_SHA = "6b25c9d5a434dbf8a51313d44acc4c22e3127eff"
# WORKSPACE_RUN_ID = 12
# WORKSPACE_POLICY_PATH = SMOKE_DIR / "workspace-policy.json"
# WORKSPACE_CONTEXT_PATHS = ("app.py",)

CRITERIA_PATH = A04_DIR / "EQUIPFLOW_TEST02_requirements.json"
TECH_SPEC_PATH: Path | None = None
DRAFT_AC_ID = "AC-001-01"
DRAFT_CONTEXT_PATHS: tuple[Path, ...] = ()

CANDIDATE_REPO: Path | None = None
CANDIDATE_SHA = ""
WORKSPACE_RUN_ID: int | None = None
WORKSPACE_POLICY_PATH: Path | None = None
WORKSPACE_CONTEXT_PATHS: tuple[str, ...] = ()
EXPLAIN_FAILURES = True

def build_test_plan(
    criteria: list[AcceptanceCriterion],
    tech_spec: str,
    generate_json: Callable[[str], str],
    *,
    feature_behaviors: dict[str, str] | None = None
) -> TestPlan:
    """확정된 완료 조건의 테스트 계획을 LLM으로 만들고, 필수 조건 누락과 파일 경로·함수 이름을 검사한다."""
    pending_ac_ids = [
        criterion["id"] for criterion in criteria if criterion["origin"] == "미정"
    ]

    plannable = {
        criterion["id"]: criterion for criterion in criteria if criterion["origin"] != "미정"
    }

    if not plannable:
        return {"items": [], "pending_ac_ids": pending_ac_ids}

    prompt_criteria = [
        {key: value for key, value in criterion.items() if key != "source"}
        for criterion in plannable.values()
    ]

    prompt = _plan_prompt(prompt_criteria, tech_spec, feature_behaviors, classify=False)
    return _validate_plan_items(json.loads(generate_json(prompt)), plannable, pending_ac_ids)


def _plan_prompt(
    prompt_criteria: list[dict], tech_spec: str,
    feature_behaviors: dict[str, str] | None, *, classify: bool,
) -> str:
    criteria_json = json.dumps(
        prompt_criteria,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    feature_details_json = json.dumps(
        feature_behaviors or {},
        ensure_ascii=False,
        separators=(",", ":"),
    )

    output_rule = (
        "JSON 객체의 kinds에 모든 조건 ID별 분류(정상·실패·경계)를, items에 테스트 계획 배열을 넣으세요."
        if classify else "테스트 계획을 JSON 배열로 반환하세요."
    )
    return f"""
아래 완료 조건을 검증할 테스트 계획을 작성하세요.
- required가 true인 완료 조건마다 최소 한 건을 계획하세요.
- 완료 조건을 충분히 검증하는데 필요한 만큼만 항목을 만드세요.
- ac_id는 입력에 있는 완료 조건 ID를 그대로 사용하세요.
- 기술 명세를 참고해 method를 'API', '화면', '명령' 중 하나로 정하세요.
- 각 항목에는 ac_id, method, test_file, test_name을 넣으세요.
- {output_rule}
- API,화면,명령 테스트 모두가 pytest가 수집할 수 있는 test_*.py 파일로 계획하세요.
- 테스트 함수명은 test_AC_001_03_account_lockout처럼 완료 조건 ID를 포함하세요. ID의 하이픈은 밑줄로 바꾸세요.

완료 조건
{criteria_json}

기술 명세
{tech_spec}

기능 상세 설명
{feature_details_json}

인증 방식과 HTTP 상태 코드는 완료 조건, 기능 상세 설명, 기술 명세에 근거가 있을 때만 구체적으로 적으세요.
""".strip()


def _validate_plan_items(
    raw_items: object, plannable: dict[str, AcceptanceCriterion], pending_ac_ids: list[str],
) -> TestPlan:
    if not isinstance(raw_items, list):
        raise ValueError("테스트 계획은 JSON 배열이어야 합니다.")

    items: list[TestPlanItem] = []
    covered_ids: set[str] = set()
    test_targets: set[tuple[str, str]] = set()

    for index, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{index}번째 테스트 계획은 JSON 객체여야 합니다.")

        for field in ("ac_id", "test_file", "test_name"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{index}번째 테스트 계획의 {field}가 비어 있거나 잘못되었습니다.")

        ac_id = item["ac_id"]
        if ac_id not in plannable:
            raise ValueError(f"계획 대상에 없는 완료 조건입니다. {ac_id}")

        if item.get("method") not in ("API", "화면", "명령"):
            raise ValueError(f"{ac_id}의 테스트 방식이 잘못되었습니다.")

        test_file = item["test_file"]
        path_parts = test_file.split("/")

        if (
            "\\" in test_file
            or ":" in test_file
            or any(part in {"", ".", ".."} for part in path_parts)
        ):
            raise ValueError(
                f"{ac_id}의 테스트 파일은 저장소 기준 상대 경로여야 합니다. {test_file}"
            )

        filename = PurePosixPath(test_file).name
        if not filename.startswith("test_") or not test_file.endswith(".py"):
            raise ValueError(
                f"{ac_id}의 파일명은 test_*.py 형식이어야 합니다. {test_file}"
            )

        prefix = f"test_{ac_id.replace('-', '_')}_"
        name = item["test_name"]
        if not name.isidentifier() or not name.startswith(prefix):
            raise ValueError(f"테스트 함수 이름은 {prefix}로 시작해야 합니다.")

        target = (test_file, name)
        if target in test_targets:
            raise ValueError(f"중복된 테스트입니다. {test_file} / {name}")
        test_targets.add(target)

        items.append(cast(TestPlanItem, item))
        covered_ids.add(ac_id)

    missing_ids = [
        ac_id for ac_id, criterion in plannable.items() if criterion["required"] and ac_id not in covered_ids
    ]
    if missing_ids:
        raise ValueError(f"필수 완료 조건의 테스트가 누락되었습니다. {', '.join(missing_ids)}")

    return {"items": items, "pending_ac_ids": pending_ac_ids}


def create_model_call(model_id: str) -> Callable[[str], str]:
    """모델 호출 함수를 만들고 요청별 토큰 사용량을 기록한다."""
    from datetime import datetime, timezone
    from uuid import uuid4
    
    from langchain.chat_models import init_chat_model

    model = init_chat_model(model_id)
    log_path = A04_DIR / "llm_usage.jsonl"
    trace_id = uuid4().hex
    call_no = 0

    def call_model(prompt: str) -> str:
        nonlocal call_no
        call_no += 1

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "trace_id": trace_id,
            "call_no": call_no,
            "stage": sys._getframe(1).f_code.co_name,
            "model_id": model_id,
            "prompt_chars": len(prompt),
        }

        try:
            response = model.invoke(prompt)
        except Exception as error:
            record["status"] = "error"
            record["error_type"] = type(error).__name__
            raise
        else:
            record["status"] = "ok"
            record["usage"] = response.usage_metadata
        finally:
            try:
                with log_path.open("a", encoding="utf-8") as log_file:
                    log_file.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError as error:
                print(
                    f"LLM 사용량 로그를 저장하지 못했습니다. {error}",
                    file=sys.stderr,
                )

        text = response.text.strip()
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```") and lines[-1] == "```":
            text = "\n".join(lines[1:-1]).strip()

        if not text:
            raise RuntimeError(f"{model_id} 모델의 응답이 비어 있습니다.")

        return text

    return call_model

def create_configured_model_call() -> Callable[[str], str]:
    """A04 폴더의 .env에서 선택한 공급자의 모델과 API 키를 확인해 모델 호출 함수를 만든다."""
    from dotenv import load_dotenv

    load_dotenv(A04_DIR / ".env")

    model_var, key_var = MODEL_ENV_VARS[MODEL_PROVIDER]
    model_name = os.getenv(model_var, "").strip()
    api_key = os.getenv(key_var, "").strip()

    missing = [name for name, value in ((model_var, model_name), (key_var, api_key)) if not value]
    if missing:
        raise SystemExit(f".env에 값을 설정하세요. {', '.join(missing)}")

    prefix = f"{MODEL_PROVIDER}:"
    return create_model_call(prefix + model_name.removeprefix(prefix))


def load_criteria_for_planning(
    data: object,
    classify: Callable[[str], str],
    *,
    required_by_default: bool
) -> list[AcceptanceCriterion]:
    """완료 조건 목록을 검증하거나, 기획 JSON의 출시 대상 기능에서 조건을 추출하고 정상·실패·경계로 분류한다."""
    if isinstance(data, list):
        return parse_acceptance_criteria(data)

    if not isinstance(data, dict):
        raise ValueError("완료 조건 배열 또는 기획 JSON 객체가 필요합니다.")

    criteria_by_id = _extract_requirement_rows(data, required_by_default)
    conditions = {ac_id: row["condition"] for ac_id, row in criteria_by_id.items()}
    prompt = (
        "각 완료 조건을 정상, 실패, 경계 중 하나로 분류하세요."
        "완료 조건 ID를 키로, 분류값을 값으로 하는 JSON 객체만 반환하세요. \n\n"
        + json.dumps(conditions, ensure_ascii=False)
    )
    kinds = json.loads(classify(prompt))
    return _apply_kinds(criteria_by_id, kinds)


def _extract_requirement_rows(data: dict, required_by_default: bool) -> dict[str, dict[str, object]]:
    scope = data.get("release_scope")
    if not isinstance(scope, dict) or not isinstance(scope.get("features"), list):
        raise ValueError("기획 JSON에 release_scope.features 배열이 필요합니다.")

    criteria_by_id: dict[str, dict[str, object]] = {}

    for feature_index, feature in enumerate(scope["features"]):
        if feature["included_in_release"] is not True:
            continue

        feature_id = feature["id"]
        criteria_path = f"release_scope.features[{feature_index}].done_criteria"
        done_criteria = feature.get("done_criteria")

        if not isinstance(done_criteria, list):
            raise ValueError(f"{criteria_path}는 JSON 배열이어야 합니다.")

        for condition_index, condition in enumerate(done_criteria):
            source = f"{criteria_path}[{condition_index}]"

            if not isinstance(condition, str) or not condition.strip():
                raise ValueError(f"완료 조건은 비어 있지 않은 문자열이어야 합니다. {source}")

            ac_id = f"AC-{feature_id.removeprefix('FEAT-')}-{condition_index + 1:02d}"
            if ac_id in criteria_by_id:
                raise ValueError(f"중복된 완료 조건 ID입니다. {ac_id}")

            criteria_by_id[ac_id] = {
                "id": ac_id,
                "feature_id": feature_id,
                "condition": condition,
                "source": source,
                "origin": "명시",
                "required": required_by_default
            }

    if not criteria_by_id:
        raise ValueError("출시 대상 기능의 done_criteria가 비어 있습니다.")

    return criteria_by_id


def _apply_kinds(criteria_by_id: dict[str, dict[str, object]], kinds: object) -> list[AcceptanceCriterion]:
    if not isinstance(kinds, dict) or kinds.keys() != criteria_by_id.keys():
        raise ValueError("분류 응답의 완료 조건 ID가 입력과 일치해야 합니다.")

    rows = [
        {**row, "kind": kinds[ac_id]}
        for ac_id, row in criteria_by_id.items()
    ]
    return parse_acceptance_criteria(rows)


def extract_tech_spec(data: object) -> str:
    """기획 JSON의 release_scope에서 테스트 계획에 필요한 기술 명세를 추출한다."""
    scope = data.get("release_scope") if isinstance(data, dict) else None
    if not isinstance(scope, dict):
        raise ValueError("기획 JSON의 release_scope 또는 별도 기술 명세 파일이 필요합니다.")

    fields = (
        "project_type",
        "supported_platforms",
        "tech_stack",
        "service_components_and_integrations",
        "access_install_and_run"
    )
    context = {name: scope[name] for name in fields if scope.get(name)}

    if not context:
        raise ValueError("release_scope에 기술 관련 정보가 비어 있습니다.")

    return json.dumps(context, ensure_ascii=False, separators=(",", ":"))

async def run_workspace_plan(
    criteria: list[AcceptanceCriterion],
    plan: TestPlan,
    tech_spec: str,
    feature_behaviors: dict[str, str],
    call_model: Callable[[str], str],
    *,
    candidate_repo: Path,
    candidate_sha: str,
    run_id: int | None,
    policy_path: Path | None,
    context_paths: tuple[str, ...],
    workspace_server_path: Path,
    context_paths_by_feature: dict[str, tuple[str, ...]] | None = None,
    explain_failures: bool = True,
) -> dict[str, object]:
    """후보 저장소의 참고 코드를 Workspace에서 읽고, 테스트 초안을 작성해 실행한 뒤 결과를 반환한다."""
    from importlib.util import find_spec
    from mcp import Client, StdioServerParameters

    if find_spec("pytest") is None:
        raise RuntimeError("A04 가상환경에 pytest를 설치하세요.")

    if not candidate_sha or run_id is None or policy_path is None or not context_paths:
        raise ValueError("후보 SHA, 실행 ID, 정책 파일, 참고 파일 경로를 입력하세요.")

    if not workspace_server_path.is_file():
        raise FileNotFoundError(
            f"Workspace 서버 파일을 찾을 수 없습니다. {workspace_server_path}"
        )

    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-B", str(workspace_server_path),
            "--repo", str(candidate_repo),
            "--sha", candidate_sha,
            "--run-id", str(run_id),
            "--policy", str(policy_path),
            "--image", "unused",
        ],
    )

    async with Client(server) as client:
        source_by_path = {}
        for path in dict.fromkeys(context_paths):
            file = await call_workspace(client, "read_file", {"path": path})
            source_by_path[path] = f"파일 {path}\n{file['content']}"

        contexts = {
            feature_id: "\n\n".join(source_by_path[path] for path in paths)
            for feature_id, paths in (context_paths_by_feature or {}).items()
            if paths
        }

        items_by_path: dict[str, list[TestPlanItem]] = {}
        for item in plan["items"]:
            items_by_path.setdefault(item["test_file"], []).append(item)

        batch_paths = {path for path, items in items_by_path.items() if len(items) > 1}
        if batch_paths:
            listing = await call_workspace(client, "list_files", {"directory": "."})
            batch_paths.difference_update(listing["files"])
            if batch_paths and listing["truncated"]:
                raise RuntimeError("파일 목록이 잘려 새 테스트 파일인지 확인할 수 없습니다.")

        criteria_by_id = {ac["id"]: ac for ac in criteria}
        paths_by_feature = context_paths_by_feature or {}
        new_files = {}
        for path, items in items_by_path.items():
            if path not in batch_paths:
                continue
            source_paths = dict.fromkeys(
                source_path
                for item in items
                for source_path in (
                    paths_by_feature.get(criteria_by_id[item["ac_id"]]["feature_id"]) or context_paths
                )
            )
            file_context = "\n\n".join(source_by_path[p] for p in source_paths)
            new_files[path] = generate_new_test_file(
                items, criteria_by_id, tech_spec, file_context, feature_behaviors, call_model,
            )

        remaining_plan: TestPlan = {
            "items": [item for item in plan["items"] if item["test_file"] not in new_files],
            "pending_ac_ids": plan["pending_ac_ids"],
        }
        drafts = generate_test_drafts(
            remaining_plan,
            criteria,
            tech_spec,
            "\n\n".join(source_by_path.values()),
            call_model,
            feature_behaviors=feature_behaviors,
            repo_context_by_feature=contexts
        )

        sha, execution, results, analysis = await execute_test_plan(
            client, candidate_sha, criteria, plan, drafts,
            generate_code=call_model,
            generate_analysis=call_model if explain_failures else None,
            candidate_repo=candidate_repo,
            new_files=new_files,
        )

    return {
        "test_commit_sha": sha,
        "execution": execution,
        "results_by_ac": results,
        "failure_analysis": analysis,
    }


def build_plan_from_requirements(
    requirements: dict,
    call_model: Callable[[str], str],
    *,
    tech_spec: str | None = None,
) -> tuple[list[AcceptanceCriterion], TestPlan, str, dict[str, str]]:
    """요구사항의 조건 분류와 테스트 계획을 한 번에 생성하고 각각 검증한다."""
    if tech_spec is None:
        tech_spec = extract_tech_spec(requirements)
    rows = _extract_requirement_rows(requirements, required_by_default=True)
    feature_behaviors = {
        feature["id"]: feature["behavior_and_value"]
        for feature in requirements["release_scope"]["features"]
        if feature["included_in_release"] is True
        and isinstance(feature.get("behavior_and_value"), str)
    }

    prompt_rows = [{k: v for k, v in row.items() if k != "source"} for row in rows.values()]
    prompt = _plan_prompt(prompt_rows, tech_spec, feature_behaviors, classify=True)
    result = json.loads(call_model(prompt))
    if not isinstance(result, dict):
        raise ValueError("분류와 테스트 계획 응답은 JSON 객체여야 합니다.")
    criteria = _apply_kinds(rows, result.get("kinds"))
    plan = _validate_plan_items(result.get("items"), {ac["id"]: ac for ac in criteria}, [])
    return criteria, plan, tech_spec, feature_behaviors


async def run_a04(
    requirements: dict,
    *,
    candidate_repo: Path,
    candidate_sha: str,
    run_id: int,
    policy_path: Path,
    context_paths: tuple[str, ...],
    workspace_server_path: Path,
    call_model: Callable[[str], str],
    context_paths_by_feature: dict[str, tuple[str, ...]] | None = None,
    explain_failures: bool = True,
) -> dict[str, object]:
    """전달받은 요구사항과 후보 실행 정보로 T01부터 T04까지 수행하고 실행 ID와 테스트 결과를 반환한다."""
    criteria, plan, tech_spec, feature_behaviors = build_plan_from_requirements(
        requirements, call_model,
    )

    result = await run_workspace_plan(
        criteria, plan, tech_spec, feature_behaviors, call_model,
        candidate_repo=candidate_repo,
        candidate_sha=candidate_sha,
        run_id=run_id,
        policy_path=policy_path,
        context_paths=context_paths,
        context_paths_by_feature=context_paths_by_feature,
        explain_failures=explain_failures,
        workspace_server_path=workspace_server_path,
    )

    return {"run_id": run_id, **result}


def main() -> None:
    """로컬 설정으로 입력 파일을 읽고, 선택된 실행 방식에 따라 계획·테스트 초안·실행 결과를 출력한다."""
    missing_paths = [path for path in (CRITERIA_PATH, TECH_SPEC_PATH) if path is not None and not path.is_file()]
    if missing_paths:
        paths = "\n".join(str(path) for path in missing_paths)
        raise SystemExit(f"입력 파일을 찾을 수 없습니다.\n{paths}")

    with CRITERIA_PATH.open(encoding="utf-8-sig") as file:
        data = json.load(file)

    tech_spec = (
        TECH_SPEC_PATH.read_text(encoding="utf-8-sig")
        if TECH_SPEC_PATH is not None
        else extract_tech_spec(data)
    )
    call_model = create_configured_model_call()

    if isinstance(data, dict):
        criteria, plan, tech_spec, feature_behaviors = build_plan_from_requirements(
            data, call_model, tech_spec=tech_spec,
        )
    else:
        criteria = load_criteria_for_planning(data, call_model, required_by_default=True)
        feature_behaviors = {}
        plan = build_test_plan(criteria, tech_spec, call_model)

    if CANDIDATE_REPO is not None:
        run_criteria = criteria
        run_plan = plan

        if WORKSPACE_AC_ID is not None:
            selected_items = [
                item for item in plan["items"] if item["ac_id"] == WORKSPACE_AC_ID
            ]
            if not selected_items:
                raise ValueError(f"실행할 테스트 계획이 없습니다. {WORKSPACE_AC_ID}")

            run_criteria = [
                ac for ac in criteria if ac["id"] == WORKSPACE_AC_ID
            ]
            run_plan = {"items": selected_items, "pending_ac_ids": []}

        result = asyncio.run(
            run_workspace_plan(
                run_criteria, run_plan, tech_spec, feature_behaviors, call_model,
                candidate_repo=CANDIDATE_REPO,
                candidate_sha=CANDIDATE_SHA,
                run_id=WORKSPACE_RUN_ID,
                policy_path=WORKSPACE_POLICY_PATH,
                context_paths=WORKSPACE_CONTEXT_PATHS,
                explain_failures=EXPLAIN_FAILURES,
                workspace_server_path=(
                    A04_DIR.parents[1] / "workspace-server" / "workspace_server.py"
                ),
            )
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if DRAFT_CONTEXT_PATHS:
        item = next(
            (item for item in plan["items"] if item["ac_id"] == DRAFT_AC_ID),
            None,
        )
        if item is None:
            raise ValueError(f"테스트 계획에서 {DRAFT_AC_ID}를 찾을 수 없습니다.")

        criterion = next(ac for ac in criteria if ac["id"] == DRAFT_AC_ID)
        repo_context = "\n\n".join(
            f"파일 {path.name}\n{path.read_text(encoding='utf-8-sig')}"
            for path in DRAFT_CONTEXT_PATHS
        )
        feature_detail = feature_behaviors.get(criterion["feature_id"], "")

        draft = generate_test_draft(
            item=item,
            criterion=criterion,
            tech_spec=tech_spec,
            feature_behavior=feature_detail,
            repo_context=repo_context,
            generate_code=call_model
        )

        print(draft["code"])
        return

    print(json.dumps(plan, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
