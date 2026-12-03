# Orbit QA Agent

Orbit의 A04 사전 검사와 G4 배포 승인 사이에 추가할 QA 단계입니다. A04가 검증한 커밋을 대상으로 기능과 보안을 확인하고, 발견한 결함을 GitHub 이슈로 남깁니다.

```text
A04 사전 검사 통과 → QA → G4 배포 승인 → A05 게시·배포 → A04 배포 후 검사
```

## 현재 구현

| 파일 | 역할 |
| --- | --- |
| [qa_contract.py](qa_contract.py) | Orbit과 주고받을 QA 요청 및 결과 타입을 정의하고, `can_open_g4()`로 G4 진입 조건을 확인합니다. |
| [qa_workspace.py](qa_workspace.py) | `git archive`로 `tested_sha`의 파일을 꺼냅니다. 호출자가 지정한 일반 파일을 임시 폴더에 준비하고, `with` 블록 종료 시 정리합니다. |
| [qa_security.py](qa_security.py) | OSV-Scanner로 잠금 파일 하나를 검사합니다. 취약 의존성을 찾으면 패키지, 버전, 취약점 ID, 잠금 파일 경로, 검증 SHA가 담긴 이슈 초안으로 변환할 수 있습니다. |
| [publish_qa_issue.py](publish_qa_issue.py) | 표준 입력으로 이슈 초안 JSON 한 건을 받아 `gh issue create`로 발행하고, 성공하면 이슈 URL을 출력합니다. |

## 커밋과 검증 범위

- QA 입력의 `repository_path`는 로컬 후보 저장소를 가리킵니다. 검증 대상은 Orbit이 A04 통과 후 `runs.tested_sha`에 기록한 전체 커밋 SHA입니다. A03에서 만든 실행 설정은 이 커밋의 앱을 띄우는 데 사용합니다.
- `runtime_files`에는 저장소 루트 기준의 파일 경로를 지정합니다. `docker-compose.yml`은 필수이며, 앱 실행 파일과 SCA에 필요한 잠금 파일도 목적에 맞게 포함합니다. 이 목록으로 QA 작업 폴더에 들어갈 파일을 제어합니다.
- `QAResult`에는 검사한 `tested_sha`, 검증한 출시 기능 ID, 발견한 결함 수, 발행된 이슈 URL, 필수 보안 검사 전체의 상태가 들어갑니다.

## OSV 의존성 검사 사용 예시

Python 3.12와 Git, OSV-Scanner v2가 필요합니다. 아래의 저장소 경로와 전체 SHA는 실제 A04 결과로 바꾸고, 잠금 파일은 후보 저장소에 있는 경로를 지정합니다.

```python
from qa_contract import QAInput
from qa_security import build_osv_issue_drafts, run_osv_scan
from qa_workspace import prepare_qa_workspace

request: QAInput = {
    "run_id": 12,
    "project_id": 3,
    "task": "pre_deploy_qa",
    "inputs": {
        "repository_path": "/path/to/candidate-repo",
        "tested_sha": "<A04가 검증한 전체 SHA>",
    },
    "constraints": {"timeout_seconds": 60},
}
lockfile = "frontend/package-lock.json"

with prepare_qa_workspace(request, {"docker-compose.yml", lockfile}) as workspace:
    sca = run_osv_scan(
        workspace,
        lockfile,
        timeout_seconds=request["constraints"]["timeout_seconds"],
    )

drafts = build_osv_issue_drafts(
    sca,
    tested_sha=request["inputs"]["tested_sha"],
    lockfile=lockfile,
)
```

| SCA 상태 | 의미 |
| --- | --- |
| `pass` | 패키지를 검사했고 OSV에서 알려진 취약 의존성을 발견하지 않았습니다. |
| `fail` | 알려진 취약성이 있는 의존성을 발견했습니다. 이슈 초안을 생성할 수 있습니다. |
| `not_run` | 잠금 파일을 지정하지 않았거나 OSV가 검사 대상 패키지를 찾지 못했습니다. |
| `error` | 파일 경로, 도구 실행, 시간 초과 또는 보고서 처리에 문제가 생겼습니다. |

초안 생성 시 같은 패키지 및 버전에서 OSV가 별칭으로 묶은 취약점 ID는 한 건으로 정리됩니다. 검사 상태는 `sca["status"]`로 확인합니다. 초안이 0건이어도 검사 상태는 오류 또는 미실행일 수 있습니다.

## GitHub 이슈 발행

발행 단계에는 GitHub CLI(`gh`)와 다음 환경 변수가 필요합니다.

| 환경 변수 | 값 |
| --- | --- |
| `QA_ISSUE_REPO` | Orbit 실행 계획의 대상 GitHub 저장소. `owner/repo` 형식입니다. |
| `QA_ISSUE_STATE_DIR` | 발행 기록을 재실행 간 유지하는 폴더입니다. |
| `GH_TOKEN` | 대상 저장소에 이슈를 생성할 권한이 있는 발행용 토큰입니다. |

`drafts`에서 초안 한 건을 `title`과 `body`가 들어 있는 UTF-8 JSON 객체로 저장한 뒤 발행 명령의 표준 입력으로 전달합니다. 이 명령은 실제 GitHub 이슈를 생성합니다. 다음 예시는 Orbit 서버의 셸에서 QA Agent 폴더를 작업 디렉터리로 사용합니다.

```bash
python -X utf8 publish_qa_issue.py < issue-draft.json
```

성공한 URL은 `QAResult.issue_urls`에 담습니다. 발행기는 같은 대상 저장소, 제목, 본문으로 만든 키를 보관하고, 같은 키를 다시 받으면 기록된 URL을 반환합니다. 타임아웃 등으로 결과가 불분명할 때는 `pending`을 유지합니다. 같은 키의 재요청은 중단되며, 본문의 `orbit-qa` 기록 ID로 GitHub에서 발행 여부를 확인할 수 있습니다.

## G4 진입 조건

다음 조건을 모두 충족하면 제어기가 G4 승인 요청을 열 수 있습니다.

1. QA 실행 상태가 `completed`입니다.
2. QA와 A04가 검증한 SHA가 일치합니다.
3. 확정된 출시 범위의 기능 ID가 모두 검증된 기능 목록에 포함됩니다.
4. 발견한 결함 수가 0건입니다. 이슈 발행이 실패해도 발견한 결함은 집계에 남습니다.
5. 필수 보안 검사 전체의 `security_status`가 `pass`입니다.

OSV 한 건이 통과하면 해당 잠금 파일의 SCA가 완료된 것입니다. 전체 보안 상태는 해당 프로젝트에 적용되는 필수 검사 결과를 합쳐 결정합니다.

## 연동이 남은 부분

- A04 통과 후 Orbit 제어기에서 QA를 호출하는 단계와, 같은 `tested_sha`로 QA용 Docker Compose 환경을 실행해 URL을 얻는 단계
- Claude CLI와 Playwright MCP를 사용하는 1차 블라인드 탐색 및 2차 요구사항 검증. 1차는 QA용 URL과 접속 정보로 시작하고, 2차에서 기획서, 명세서, 필요한 코드를 제공합니다.
- SAST 및 테스트 계정 기반 인증·권한·세션 검증, 필수 보안 검사 결과 집계
- Claude CLI 발행 도구에 이슈 초안을 넘기고, 이슈 URL과 QA 상태를 Orbit 실행 기록에 연결하는 단계. 결함을 수정한 새 커밋은 A04와 QA를 다시 거친 뒤 G4로 넘어갑니다.
