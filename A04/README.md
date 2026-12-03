# A04 팀 연동

실행 제어기가 A04를 비동기로 호출하고, 배포 전후 결과를 같은 `run_id`에 기록한다. 아래 코드는 제어기의 `async` 함수 안에서 호출하는 예시다.

## 1. A03 → A04 배포 전 검사

기획 단계의 요구사항 `dict`와 A03의 후보 커밋 SHA를 넘긴다. `candidate_repo`는 A04가 접근할 수 있는 로컬 Git 저장소이며, `context_paths`는 그 저장소 기준의 참고 파일 목록이다. 제어기가 만든 Workspace 정책 파일은 후보 저장소 밖에 두고, 테스트 파일 쓰기 경로와 기능 ID를 승인한다. 모델 설정은 실행 환경 변수나 A04의 로컬 `.env`에서 읽는다.

```python
from pathlib import Path

from A04.planning import create_configured_model_call, run_a04

result = await run_a04(
    requirements=received_requirements,
    candidate_repo=Path(candidate_repo_path),
    candidate_sha=candidate_sha,
    run_id=run_id,
    policy_path=Path(workspace_policy_path),
    context_paths=tuple(source_paths),
    workspace_server_path=Path(workspace_server_path),
    call_model=create_configured_model_call(),
)
```

## 2. A04 → A03 또는 A05 결과 전달

| 결과 | 제어기에서 할 일 |
| --- | --- |
| `execution.status`가 `exited`, `execution.exit_code`가 `0`, 필수 조건이 모두 `pass` | `test_commit_sha`를 검사 통과 SHA로 기록하고 A05에 넘긴다. |
| 테스트 실패 | `test_commit_sha`와 `failure_analysis`를 A03에 넘긴다. A03에서 테스트를 포함한 수정 커밋 SHA를 받으면 같은 실행에서 재검사한다. |
| 필수 조건 `not_run` 또는 테스트 실행 오류 | `execution`과 `results_by_ac`를 기록하고 배포를 보류한다. |

A04가 테스트를 추가하면 `test_commit_sha`는 A03의 최초 `candidate_sha`와 다를 수 있다. 재검사가 통과하면 재검사한 SHA를 A05에 넘긴다. 제어기는 팀 명세의 5회 한도를 적용한다.

동일한 계획으로 재검사하려면 처음에 `build_plan_from_requirements()`로 만든 `criteria`와 `plan`을 제어기에 보관하고 `run_workspace_plan()`을 호출한다. 이후 수정 SHA는 `run_candidate_tests()`로 실행하고 `summarize_test_results()`에 보관한 조건과 계획을 넘겨 집계한다.

## 3. A05 → A04 배포 후 검사

A05는 실제 배포 URL과 SHA를 제어기에 넘긴다. 제어기는 해당 실행의 완료 조건과 검사 함수 목록을 [`run_post_deploy_checks()`](generation.py)에 전달한다. 아래 등록은 EQUIPFLOW 로그인 조건의 예시이며, 테스트 계정은 실행 환경에서 가져온다.

```python
from functools import partial

from A04.generation import check_employee_login, run_post_deploy_checks

post_deploy = await run_post_deploy_checks(
    run_id=run_id,
    deployed_url=deployed_url,
    deployed_sha=deployed_sha,
    criteria=criteria,
    checks={
        "AC-001-01": partial(
            check_employee_login, email=test_email, password=test_password,
        ),
    },
)
```

`post_deploy`의 `deployed_sha`, `results_by_ac`, `errors_by_ac`를 같은 `run_id`에 기록한다. 필수 조건은 검사를 등록해야 하며, 등록이 빠진 조건은 `not_run`이 된다. 필수 조건이 모두 `pass`면 실행을 완료 처리한다. 배포 후 화면 검사 환경에는 Playwright와 Chromium이 필요하다.
