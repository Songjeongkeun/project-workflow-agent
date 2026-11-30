import json
import os
import asyncio
import sys

from pathlib import Path, PurePosixPath
from typing import Callable, cast

if __package__:
    from .generation import generate_test_draft, call_workspace, generate_test_drafts, execute_test_plan
    from .schemas import AcceptanceCriterion, TestPlan, TestPlanItem, parse_acceptance_criteria
else:
    from generation import generate_test_draft, call_workspace, generate_test_drafts, execute_test_plan
    from schemas import AcceptanceCriterion, TestPlan, TestPlanItem, parse_acceptance_criteria

# WORKSPACE_BACKEND = "docker"
WORKSPACE_BACKEND = "local"

A04_DIR = Path(__file__).resolve().parent

# 사용할 제공자를 anthropic, openai, google_genai 중 선택하세요.
MODEL_PROVIDER = "anthropic"
MODEL_ENV_VARS = {
    "anthropic": ("ANTHROPIC_MODEL", "ANTHROPIC_API_KEY"),
    "openai": ("OPENAI_MODEL", "OPENAI_API_KEY"),
    "google_genai": ("GOOGLE_MODEL", "GOOGLE_API_KEY"),
}

SMOKE_DIR = Path(r"C:\Users\SHJ\Documents\Codex\A04-local-smoke-wesh3toi")

# WORKSPACE_AC_ID:str | None = "AC-001-01"
WORKSPACE_AC_ID:str | None = None

CRITERIA_PATH = SMOKE_DIR / "requirements.json"
TECH_SPEC_PATH = None
DRAFT_AC_ID = "AC-001-01"
DRAFT_CONTEXT_PATHS: tuple[Path, ...] = ()

CANDIDATE_REPO = SMOKE_DIR / "candidate"
CANDIDATE_SHA = "6b25c9d5a434dbf8a51313d44acc4c22e3127eff"
WORKSPACE_RUN_ID = 12
WORKSPACE_POLICY_PATH = SMOKE_DIR / "workspace-policy.json"
WORKSPACE_CONTEXT_PATHS = ("app.py",)

# CRITERIA_PATH = A04_DIR / "EQUIPFLOW_TEST02_requirements.json"
# TECH_SPEC_PATH: Path | None = None
# DRAFT_AC_ID = "AC-001-01"
# DRAFT_CONTEXT_PATHS: tuple[Path, ...] = ()

# CANDIDATE_REPO: Path | None = None
# CANDIDATE_SHA = ""
# WORKSPACE_RUN_ID: int | None = None
# WORKSPACE_POLICY_PATH: Path | None = None
# WORKSPACE_CONTEXT_PATHS: tuple[str, ...] = ()

def build_test_plan(
    criteria: list[AcceptanceCriterion],
    tech_spec: str,
    generate_json: Callable[[str], str],
    *,
    feature_behaviors: dict[str, str] | None = None
) -> TestPlan:
    pending_ac_ids = [
        criterion["id"] for criterion in criteria if criterion["origin"] == "미정"
    ]

    plannable = {
        criterion["id"]: criterion for criterion in criteria if criterion["origin"] != "미정"
    }

    if not plannable:
        return {"items": [], "pending_ac_ids": pending_ac_ids}

    criteria_json = json.dumps(list(plannable.values()), ensure_ascii=False)
    feature_details_json = json.dumps(feature_behaviors or {}, ensure_ascii=False)

    prompt = f"""
아래 완료 조건을 검증할 테스트 계획을 작성하세요.
- required가 true인 완료 조건마다 최소 한 건을 계획하세요.
- 완료 조건을 충분히 검증하는데 필요한 만큼만 항목을 만드세요.
- ac_id는 입력에 있는 완료 조건 ID를 그대로 사용하세요.
- 기술 명세를 참고해 method를 'API', '화면', '명령' 중 하나로 정하세요.
- 각 항목에는 ac_id, method, test_file, test_name을 넣으세요.
- 테스트 코드 작성은 다음 단계에서 하므로 JSON 배열만 반환하세요.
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

    raw_items = json.loads(generate_json(prompt))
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
        filename = PurePosixPath(test_file).name
        if not filename.startswith("test_") or not test_file.endswith(".py"):
            raise ValueError(f"{ac_id}의 파일명은 test_*.py 형식이어야 합니다. {test_file}")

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
    from langchain.chat_models import init_chat_model

    model = init_chat_model(model_id)

    def call_model(prompt: str) -> str:
        text = model.invoke(prompt).text.strip()

        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```") and lines[-1] == "```":
            text = "\n".join(lines[1:-1]).strip()

        if not text:
            raise RuntimeError(f"{model_id} 모델의 응답이 비어 있습니다.")

        return text

    return call_model


def create_configured_model_call() -> Callable[[str], str]:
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
    if isinstance(data, list):
        return parse_acceptance_criteria(data)

    if not isinstance(data, dict):
        raise ValueError("완료 조건 배열 또는 기획 JSON 객체가 필요합니다.")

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

    conditions = {ac_id: row["condition"] for ac_id, row in criteria_by_id.items()}
    prompt = (
        "각 완료 조건을 정상, 실패, 경계 중 하나로 분류하세요."
        "완료 조건 ID를 키로, 분류값을 값으로 하는 JSON 객체만 반환하세요. \n\n"
        + json.dumps(conditions, ensure_ascii=False)
    )
    kinds = json.loads(classify(prompt))
    if not isinstance(kinds, dict) or kinds.keys() != criteria_by_id.keys():
        raise ValueError("분류 응답의 완료 조건 ID가 입력과 일치해야 합니다.")

    rows = [
        {**row, "kind": kinds[ac_id]}
        for ac_id, row in criteria_by_id.items()
    ]
    return parse_acceptance_criteria(rows)


def extract_tech_spec(data: object) -> str:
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

    return json.dumps(context, ensure_ascii=False, indent=2)


async def run_workspace_plan(criteria, plan, tech_spec, feature_behaviors, call_model):
    from importlib.util import find_spec
    from mcp import Client, StdioServerParameters

    if find_spec("pytest") is None:
        raise RuntimeError("A04 가상환경에 pytest를 설치하세요.")

    if(
        CANDIDATE_REPO is None
        or not CANDIDATE_SHA
        or WORKSPACE_RUN_ID is None
        or WORKSPACE_POLICY_PATH is None
        or not WORKSPACE_CONTEXT_PATHS
    ):
        raise ValueError("후보 저장소, SHA, 실행, ID, 정책, 참고 파일 경로를 설정하세요.")

    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-B", str(A04_DIR.parent / "workspace-server" / "workspace_server.py"),
            "--repo", str(CANDIDATE_REPO),
            "--sha", CANDIDATE_SHA,
            "--run-id", str(WORKSPACE_RUN_ID),
            "--policy", str(WORKSPACE_POLICY_PATH),
            "--image", "unused"
        ]
    )

    async with Client(server) as client:
        parts = []
        for path in WORKSPACE_CONTEXT_PATHS:
            file = await call_workspace(client, "read_file", {"path": path})
            parts.append(f"파일 {path}\n{file['content']}")

        drafts = generate_test_drafts(
            plan, criteria, tech_spec, "\n\n".join(parts), call_model, feature_behaviors=feature_behaviors
        )

        sha, execution, results, analysis = await execute_test_plan(
            client, CANDIDATE_SHA, criteria, plan, drafts,
            generate_code=call_model,
            generate_analysis=call_model,
            candidate_repo=CANDIDATE_REPO
        )

    return {
        "test_commit_sha": sha,
        "execution": execution,
        "results_by_ac": results,
        "failure_analysis": analysis
    }


def main() -> None:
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

    criteria = load_criteria_for_planning(
        data,
        classify=call_model,
        required_by_default=True
    )

    feature_behaviors = (
        {
            feature["id"]: feature["behavior_and_value"]
            for feature in data["release_scope"]["features"]
            if feature["included_in_release"] is True
            and isinstance(feature.get("behavior_and_value"), str)
        }
        if isinstance(data, dict)
        else {}
    )

    plan = build_test_plan(
        criteria,
        tech_spec,
        generate_json=call_model,
        feature_behaviors=feature_behaviors
    )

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
                run_criteria, run_plan, tech_spec, feature_behaviors, call_model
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
