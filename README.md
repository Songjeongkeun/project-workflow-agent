# Orbit: 프로젝트 진행 지원 AI 에이전트

기획(A01) → 화면 설계(A02) → 개발(A03) → 테스트(A04) → QA(A06) → 배포(A05)를 에이전트가 맡고,
사람은 승인 지점(G1~G4)에서 확인하는 서비스입니다. QA는 번호만 A06이고 테스트와 배포 승인 사이에 들어갑니다 (아래 "QA 에이전트").

에이전트 여섯 개가 모두 연결되어 있고, `.env`에서 에이전트마다 임시 구현(stub)과 실제 구현 중 하나를 고릅니다.
아무것도 설정하지 않으면 모두 임시 구현이라, 키 없이도 G1~G4 전체 흐름을 화면에서 끝까지 돌려볼 수 있습니다.

기준 문서는 이 폴더의 docx 6개(v2.3)입니다. 예전 판(v2.0, v2.1)은 폴더에서 지웠고 Git 기록에서 볼 수 있습니다. v2.3은 지금 코드(배포 이력, A06 정적·동적 보안 검사, 화면별 디자인 텍스트, Lightsail 운영 서버까지)에 맞게 고친 문서입니다.
문서에서 `(계획)`이 붙은 내용은 아직 만들지 않은 계획입니다. v2.0과 달라진 큰 줄기는 맨 아래 "문서와 다르게 정한 것"에 적었습니다.

코드는 수업에서 배운 방식에 맞췄습니다.
- 서버: FastAPI + `sqlite3`(직접 SQL), 오류는 `HTTPException`, 실행 제어는 LangGraph `StateGraph`
- 화면: React(JavaScript, Vite), `createBrowserRouter`, Context, 커스텀 Hook, CSS Module

## 폴더

```
backend/                  FastAPI 서버
  main.py                 app = FastAPI(...), 라우터 연결, 시작할 때 init_db(), 백그라운드 작업자 2개
  config.py               설정 (저장소 맨 위의 .env에서 읽는다)
  db.py                   get_connection(), 테이블 만들기(create table ...), 조회·저장 도우미
  security.py             비밀번호 해시와 로그인 토큰
  routers/                API 45개 (auth, projects, planning, runs, approvals, changes)
  services/               DB 작업과 흐름
    planning.py           명세서·대화 접수, A01 실행, G1 확정, 변경 요청 분석
    controller.py         ★ LangGraph 실행 제어기: A02 → G2 → A03 → (G3) → A04 → A06 → (QA 결함 확인) → G4 → A05(배포·응답 확인)
    approvals.py          승인 요청과 결정
    jobs.py               에이전트를 백그라운드 스레드에서 돌린다
    agent_screen.py       에이전트 화면 여섯 개에 줄 데이터
    views.py              실행 상태 조회 모양
    notify.py             Slack 알림과 Notion 게시를 쌓고 보낸다
    notion_docs.py        Notion 페이지 내용
    publish.py            에이전트별 결과를 GitHub 브랜치로 올리고, 배포 뒤 브랜치마다 PR을 연다 (선택)
    releases.py           배포 이력: 배포 번호, 그때의 문서 사본, GitHub 릴리스
    members.py, artifacts.py, sessions.py
  agents/
    schemas.py            ★ 에이전트 입출력 모양 (TypedDict)
    stubs.py              임시 에이전트
    __init__.py           ★ 어떤 에이전트를 쓸지 고르는 곳 (AGENTS)
    a01_planner.py ~ a06_qa.py   실제 에이전트를 서버에 맞춰 부르는 연결 코드
    api_spec_doc.py       A03 기술 명세로 API 명세서 PDF를 만든다 (LLM 없음)
    qa_phase1.py, qa_security_tests.py   A06의 1차 탐색 QA와 정적·동적 보안 검사 실행기
    planning_agent/       A01 실제 에이전트 (팀원 코드, 폴더 구조 그대로)
    design_agent/         A02 실제 에이전트 (화면 계획은 Claude, Figma 작업은 Codex)
    code_agent/           A03 실제 에이전트
    A04/                  A04 실제 에이전트 (배포 전 검사)
    qa_agent/             A06 실제 에이전트 (feature/QA-agent 브랜치에서 가져옴: 탐색 QA, 보안 검사)
  integrations/           GitHub, Slack, Notion, Figma, workspace 서버 호출
  workspace_server/       ★ 파일 작업·명령·커밋·게시·배포를 검사한 뒤 대신 하는 MCP 서버
  scripts/                Slack·Notion 연결 확인
  seed_demo.py            팀원 계정과 예시 프로젝트 만들기
  create_user.py          계정 만들기
  tests/                  API 전체 흐름, 에이전트별 연결 코드(A01~A06), 알림, workspace 서버, 브랜치 게시, 배포 이력, 에이전트 화면
frontend/                 React + Vite (JavaScript)
  src/
    main.jsx, App.jsx     시작점, createBrowserRouter로 화면 연결
    api/client.js         서버 요청 함수 (API_URL = "/api")
    context/AuthContext.jsx  로그인 상태 (AuthProvider)
    hooks/useApi.js       조회 + 3초마다 다시 조회하는 커스텀 Hook
    utils/agents.js       단계 이름, 지금 일이 있는 단계 고르기
    utils/labels.js       상태·역할 같은 값을 화면에 보일 한글로 바꾼다
    components/           공통 컴포넌트 (폴더마다 X.jsx + X.module.css)
      topbar/             위쪽 줄 (프로젝트 메뉴, 결재 대기, 사용자)
      orbit/              그 아래 여섯 단계 줄
      agent/              에이전트 화면이 같이 쓰는 부품 (대화, 입력창, 결정 상자, 완료 조건 목록)
    layouts/              위쪽 줄과 단계 줄을 두르는 틀 (Outlet)
    pages/                화면 13개 + NotFound
      agent/              기획·화면 설계·개발·테스트·QA·배포 화면
    index.css             :root 색 변수 (색을 바꿀 때 여기부터 바꾼다)
docs/                     코드 안내서, 설계 문서 그림 원본(figures/)
data/                     DB, 산출물, 작업 공간, 배포 폴더, 배포 이력(releases/), 에이전트 상태 (git에 넣지 않는다)
.env.example              설정 예시. 복사해서 .env를 만든다
```

## 처음 실행

필요한 것: Python 3.12, Node.js 20 이상. 임시 에이전트만 쓸 때는 이것으로 충분합니다.

1. 서버 준비 (backend 폴더에서)

```bash
cd backend
```

```bash
python -m venv .venv
```

Windows는 `.venv\Scripts\activate`, Mac은 `source .venv/bin/activate`로 가상환경을 켭니다.

```bash
pip install -r requirements.txt
```

```bash
python seed_demo.py
```

> 이 PC처럼 `python` 명령이 없고 uv만 있으면 `uv venv --python 3.12 .venv` 후 `uv pip install -r requirements.txt`로 같은 가상환경을 만들 수 있습니다.

팀원 계정은 `jeongkeun`(송정근), `juyeong`(조주영), `hyeongjun`(심형준), `nayeong`(양나영), `suyeon`(양수연)이고
다섯 명 모두 "회의실 예약" 프로젝트에서 네 역할을 다 가지고 있어 누구나 G1~G4를 시험할 수 있습니다.
프로젝트를 만든 사람은 `jeongkeun`이라 멤버 화면에서 역할을 바꿀 수 있습니다.
처음부터 다시 하려면 `data/` 폴더를 지우고 `python seed_demo.py`를 다시 실행합니다.

2. 서버 켜기 (backend 폴더, 가상환경을 켠 상태)

```bash
uvicorn main:app --reload
```

API 문서: http://127.0.0.1:8000/docs

3. 화면 켜기 (새 터미널에서)

```bash
cd frontend
```

```bash
npm install
```

```bash
npm run dev
```

브라우저에서 http://localhost:5173 을 엽니다. `/api` 요청은 Vite가 8000번 서버로 넘깁니다 (vite.config.js).

새 계정은 운영 담당자가 서버에서 만듭니다 (회원가입 화면과 API는 없다). `--slack`과 `--github`로 Slack 사용자 ID와 GitHub 아이디를 같이 넣을 수 있습니다.

```bash
python create_user.py kim --name 김기획
```

## 흐름 한 번 돌려보기

아무 팀원 계정으로 로그인해도 됩니다 (모두 네 역할을 가지고 있다). 임시 에이전트 기준입니다.

1. 프로젝트 목록에서 회의실 예약 프로젝트를 열거나 [새 프로젝트]로 만들면 **기획** 화면이 열립니다. 요구사항 명세서(txt)를 올립니다. 양식은 같은 화면의 [빈 양식 받기]로 받습니다.
2. 임시 A01이 "주로 쓰는 사람"을 묻습니다. 오른쪽 대화에 답하면 기획서 v2가 나오고 [기획서 확정](G1)을 누를 수 있습니다. 확정 전에는 대화로 고칠 내용을 말해 초안을 다듬습니다.
3. **화면 설계**에서 그릴 화면을 보고 [이대로 그리기] → 화면이 나오면 [화면 승인](G2). 고칠 곳이 있으면 화면을 고르고 수정 요청을 보냅니다.
4. **개발**, **테스트**, **QA**가 이어서 돌고, 검사를 통과하면 **배포**에서 [배포 승인](G4) → 배포하고 서비스가 응답하는지 확인하면 완료입니다. 임시 QA는 결함 0건이라 바로 G4로 넘어갑니다.
5. 위쪽 줄의 **실행 기록**에서 추적 경로·검사 결과·승인 이력을, **변경 요청**에서 확정 뒤 변경과 영향 범위를 봅니다.

위쪽 줄 아래의 여섯 단계 줄에서 어느 단계가 일하는 중이고 누구의 승인을 기다리는지 볼 수 있습니다.

## 실제 에이전트 켜기

저장소 맨 위에 `.env`를 만들고(`.env.example` 참고) 켜려는 에이전트의 값을 넣습니다. 비워 두면 임시 구현입니다.

| 설정 | 값 | 더 필요한 것 |
|---|---|---|
| `ORBIT_A01_AGENT` | `planning_agent` | `OPENAI_API_KEY`와 `openai` 패키지. 기획서 PDF를 만들려면 LibreOffice |
| `ORBIT_A02_AGENT` | `design_agent` | `ANTHROPIC_API_KEY`, Codex CLI 로그인과 Figma MCP 연결 (`backend/agents/design_agent/README.md`) |
| `ORBIT_A03_AGENT` | `code_agent` | `ANTHROPIC_API_KEY` |
| `ORBIT_A04_AGENT` | `test_agent` | `ANTHROPIC_API_KEY`(Gemini를 쓰면 `GOOGLE_API_KEY`). 배포 전 검사. 배포 뒤에는 A05가 첫 화면과 `/version` 커밋을 확인 |
| `ORBIT_A05_AGENT` | `deployer` | Docker, `GITHUB_TOKEN`(또는 `GITHUB_PUSH_TOKEN`), 배포 저장소 설정 |
| `ORBIT_A06_AGENT` | `qa_agent` | Docker, Codex CLI 로그인, Node.js의 `npx`와 Playwright 브라우저, `reportlab`, Issues 쓰기 권한이 있는 GitHub 토큰. 보안 검사 중 의존성은 `osv-scanner`, 정적은 `semgrep`이 있을 때만 |

- A01은 OpenAI `gpt-6-luna`로 고정입니다 (planning_agent가 모델을 비교해 고른 운영 모델).
- A02·A03·A04는 Claude입니다. 기본은 `claude-sonnet-5-5`이고 A04만 `claude-opus-5-5`입니다. `ANTHROPIC_MODEL`로 바꾸며, A04는 `ORBIT_A04_MODEL`이 있으면 그것을, 없으면 `ANTHROPIC_MODEL`을 따릅니다. A05는 모델을 쓰지 않습니다.
- `ORBIT_A04_PROVIDER=google_genai`면 A04는 Gemini를 씁니다 (`GOOGLE_API_KEY`, 모델은 `ORBIT_A04_MODEL` 또는 `GOOGLE_MODEL`로 꼭 정한다).
- 실제 에이전트는 오래 걸리므로 백그라운드에서 돌고, 화면은 3초마다 다시 조회합니다. 동시에 도는 수는 `ORBIT_AGENT_WORKERS`(기본 2)입니다.
- A02는 Figma 화면마다 디자인 텍스트(txt)를 뽑아 두고, A03은 화면 계획과 함께 이것을 받아 화면을 만듭니다. 뽑지 못한 화면은 A02 요약에 이유와 함께 나옵니다.
- A03은 기술 명세로 API 명세서 PDF를 만들어 생성 프로젝트의 `docs/API_명세서.pdf`에 넣고 코드와 같은 커밋에 담습니다. PDF 변환은 기획서처럼 LibreOffice를 씁니다.
- A03은 코드를 쓸 때 읽고 쓴 파일 순서와 모델의 요약을 `data/code_agent/run{번호}/`에 남깁니다. 계획한 파일이 빠졌거나 예전 코드 그대로 남았으면 그 파일만 한 번 더 쓰게 합니다.
- 그 밖의 선택 기능 (기본은 모두 꺼짐)

| 설정 | 켜면 |
|---|---|
| `ORBIT_NOTIFY_ENABLED` | Slack 알림과 Notion 게시를 실제로 보낸다. Slack·Notion 토큰과 Node.js(npx)가 필요 |
| `ORBIT_CREATE_REPOSITORY` | 프로젝트를 만들 때 GitHub 저장소를 만들고 멤버를 협력자로 초대한다 |
| `ORBIT_PUBLISH_BRANCHES` | 단계가 끝날 때마다 결과를 에이전트별 브랜치(`A01/planning_agent` ~ `A06/qa_agent`)에 올린다. G4 승인과 상관없이 올라간다. 문서는 브랜치의 `docs/`(A01 `docs/planning`, A02 `docs/screen_plan`, A06 `docs/qa`)에 들어간다. `FIGMA_TOKEN`이 있으면 A02 브랜치에 Figma 화면 그림(2배 PNG)도 `screens/`에 함께 올린다. 프로젝트 저장소가 있으면 배포가 끝난 뒤 브랜치마다 기본 브랜치로 PR을 열고 GitHub 릴리스를 만든다 |
| `ORBIT_AUTO_MERGE_PRS` | 배포 뒤 연 PR을 바로 병합한다. 끄면 병합은 사람이 한다 |
| `ORBIT_USE_WORKSPACE` | A04의 테스트 파일 쓰기·커밋과 A05의 게시·배포가 workspace 서버를 HTTP로 거친다. 끄면 A04는 작업 공간 git에 직접 쓰고, A05는 같은 검사 함수를 서버 안에서 바로 부른다. A03은 이 값과 상관없이 작업 공간에 직접 쓴다. G3도 이 값에 따라 판단이 달라진다(아래 실행 제어기) |
| `ORBIT_USE_CONTAINER`, `ORBIT_A04_USE_CONTAINER` | 생성한 코드의 명령과 테스트를 `orbit-runner:2` 컨테이너에서 실행한다 (`docker build -t orbit-runner:2 backend/workspace_server/runner`). 이미지에 Playwright와 Chromium이 있어 A04의 화면 테스트도 돌고, 화면 테스트가 있으면 테스트 전에 프런트를 빌드한 뒤 끝나면 지운다. 끄면 서버에서 바로 실행한다 |

설정 이름과 기본값 전체는 `backend/config.py`에 있습니다. `.env.example`에는 자주 쓰는 설정을 설명과 함께 적어 두었고, 나머지(`ORBIT_QA_*`, `ORBIT_A04_PROVIDER`, `ORBIT_DEPLOY_BRANCH`, `ORBIT_ALLOWED_REPOSITORIES`, 데이터 폴더 경로 등)는 `config.py`의 주석을 봅니다.

### workspace 서버

`ORBIT_USE_WORKSPACE=true`일 때는 workspace 서버를 따로 켜야 합니다 (backend 폴더, 가상환경을 켠 상태). 주소는 `127.0.0.1:8100/mcp`입니다.

```bash
python -m workspace_server
```

도구는 `list_files`, `read_file`, `write_file`, `run_command`, `git_diff`, `git_commit`, `git_push`, `deploy_local` 여덟 개이고, 에이전트마다 쓸 수 있는 도구가 정해져 있습니다 (`workspace_server/guards.py`).
`git_push`와 `deploy_local`은 G4 승인이 난 실행의 A05만 쓸 수 있습니다. A03은 지금 이 서버를 거치지 않고 작업 공간(`data/projects/`)에 직접 쓰고 커밋합니다.

### 운영 서버

운영 서버는 AWS Lightsail(서울)의 Ubuntu 인스턴스입니다. `npm run build`로 만든 `frontend/dist`를 nginx가 도메인 주소의 https(443, certbot 인증서)로 내주고 `/api`를 8000번 서버로 넘깁니다.
방화벽은 80, 443과 배포 포트(9001~9499)만 엽니다. QA 포트(9500~)는 열지 않으므로 `ORBIT_QA_HOST=127.0.0.1`로 둡니다. SSH는 허용한 IP에서만 받습니다.
API 서버와 workspace 서버는 systemd 서비스(`orbit-api`, `orbit-workspace`)로 켭니다. 서버에는 Vite가 없으므로 `dist`는 PC에서 빌드해 올립니다.

## 에이전트 붙이기 (팀원용)

1. `backend/agents/schemas.py`에서 맡은 에이전트의 입력과 출력 모양을 확인합니다. 서버는 dict를 넘기고 dict를 돌려받습니다.

| 에이전트 | 함수 | 입력 → 출력 |
|---|---|---|
| A01 기획 | `plan(inp)` | PlanningInput → PlanningOutput |
| A02 화면 설계 | `propose_scope(ctx)`, `design(ctx)` | RunContext → FigmaScope, DesignOutput |
| A03 개발 | `develop(ctx)` | RunContext → DevelopOutput (`out_of_plan`이 있으면 G3를 거친다) |
| A04 테스트 | `test(ctx, phase, sha, url)`, `answer(question, report)` | RunContext → TestOutput, 검사 결과에 대한 질문 → 답 |
| A05 배포 | `deploy(ctx, sha)` | RunContext → DeployOutput |
| A06 QA | `qa(ctx, sha)` | RunContext → QAOutput (결함이 있어도 실패로 보지 않고, 개발 담당의 결함 확인을 기다린다) |

2. 같은 모양으로 함수를 만들고 `agents/__init__.py`에서 설정 값에 따라 `AGENTS`의 해당 자리에 넣습니다 (`a01_planner.py` ~ `a06_qa.py`가 예시).
   LangGraph로 만들었다면 `graph.invoke(...)` 결과에서 필요한 키를 꺼내 dict로 돌려주면 됩니다.
3. 에이전트는 DB를 건드리지 않습니다. 결과만 돌려주면 버전·해시·승인 요청·기록은 서버가 만듭니다.
   실패하면 `raise Exception("이유")`. 실행이 실패로 기록되고 담당 역할에게 [다시 시도]가 보입니다.
4. 가짜 에이전트를 끼워 테스트하는 예시는 `tests/test_api.py`의 `test_fix_loop_limit_and_retry`에 있습니다.

## 실행 제어기 (LangGraph)

`services/controller.py`의 `build_run_graph()`가 그래프를 만듭니다.

- 노드: `A02_scope`, `A02`, `G2`, `A03`, `G3`, `A04`, `A06`, `G4`, `A05` (단계 하나 = 노드 하나)
- 상태: `RunState(TypedDict)` = `run_id`, `step`(다음 단계), `stop`(멈춘 이유)
- `START`에서 DB의 `runs.current_step`을 보고 시작 노드를 고르고(`add_conditional_edges`),
  각 노드 뒤에서는 `stop`이 있으면 `END`, 없으면 `step`의 노드로 갑니다.
- 승인 지점에서는 승인 요청을 만들고 그래프를 끝냅니다. 사람이 승인하면 그 단계부터 그래프를 다시 실행합니다.
  반려하면 G2는 A02로, G3·G4는 A03으로 돌아갑니다. 단, 재배포 실행의 G4를 반려하면 A03으로 가지 않고 그 재배포만 취소합니다(실행은 void, 떠 있는 서비스는 그대로).
- A03으로 돌아올 때 고칠 것(반려 의견, 실패했거나 돌지 않은 필수 완료 조건, 개발 담당 요청, 개발로 보낸 QA 결함)이 있으면 코드를 처음부터 다시 쓰지 않고
  code_agent의 `revise_code`로 있는 파일에서 고칠 곳만 고칩니다. 새 파일이 필요해 아무것도 못 고치면 이유와 함께 실패합니다.
- 화면이 없는 프로젝트는 A02와 G2를 건너뜁니다. G3는 A03이 작업 계획 밖 파일을 쓰려다 막혔을 때만 엽니다(그 파일은 커밋에 없습니다).
  `ORBIT_USE_WORKSPACE`를 켜면 대신 후보 커밋에서 실제로 바뀐 파일을 계획 목록과 비교하고, Orbit이 쓰는 `docker-compose.yml`과 API 명세서 PDF는 뺍니다.
- 테스트가 실패하면 실행이 멈춥니다. 개발 담당이 [다시 개발]을 누르면 A03부터 다시 하고, 실패했거나 돌지 않은 필수 조건은 직접 확인한 뒤 이유를 적고 통과로 바꿀 수 있습니다.
  실패 횟수가 `ORBIT_FIX_RETRY_LIMIT`(기본 5)에 닿으면 한도에 닿았다고 알리고, 다시 개발을 누르면 횟수를 0부터 다시 셉니다.
  테스트가 하나도 돌지 않았으면(테스트 환경 문제일 수 있음) [다시 검사]도 보입니다. A03 없이 같은 커밋을 A04만 다시 검사하고, 실패 횟수에 세지 않습니다 (`POST /api/runs/{rid}/retry`에 `{"retest": true}`).
- A06에서 결함이 나오면 개발 담당의 QA 결함 확인에서 멈춥니다. 고칠 결함을 고르면 A03으로, 하나도 고르지 않으면 G4로 갑니다.
- 배포 결과가 승인 기록과 달라 멈추면(`deploy_check`) [다시 시도]는 A05가 아니라 G4 승인 요청부터 다시 엽니다. 다른 실패는 멈춘 단계부터 다시 합니다.
- 변경 요청을 등록해도 진행 중인 실행은 그대로 두고, 그동안 승인(G2~G4)과 재배포만 막습니다. 바뀐 기획서를 다시 확정할 때 다시 할 단계가 있으면 그 실행은 무효가 되고 새 실행이 시작되며, 없으면 그대로 이어 갑니다.

## QA 에이전트 (A06)

실행 흐름에 연결했습니다. 연결 코드는 `backend/agents/a06_qa.py`이고, 검사 도구는 `backend/agents/qa_agent/`(`feature/QA-agent` 브랜치)를 고치지 않고 부릅니다.
v2.3 문서에 반영되어 있습니다(02 1.6, 05 SCR-015).

- **위치**: A04 테스트를 통과한 다음, G4 배포 승인 앞입니다. 순서는 `A04 → A06 → G4 → A05`이고, A01~A05 번호는 그대로 둡니다.
- **하는 일**: A04가 검사한 커밋을 QA 전용 Docker Compose 프로젝트(`orbit-qa-p{번호}`, 포트 `ORBIT_QA_PORT_BASE`+번호)로 띄웁니다.
  A06은 같은 서버에서 `http://{ORBIT_QA_HOST}:{포트}`로 엽니다. `ORBIT_QA_HOST`를 비우면 `ORBIT_DEPLOY_HOST`를 씁니다.
  배포 호스트가 공개 도메인이고 방화벽이 QA 포트(9500번대)를 막는 서버에서는 `127.0.0.1`로 둡니다.
  `backend/agents/qa_phase1.py`가 qa_agent의 1차 탐색 함수를 불러, Codex와 Playwright MCP로 사전 정보 없이 화면을 눌러 보며 검사하고 PDF 보고서를 만듭니다. 끝나면 QA 환경을 내립니다.
  qa_agent의 2차 요구사항 확인은 A04 테스트 에이전트(완료 조건 검사)와 겹쳐서 쓰지 않습니다.
  보안 검사는 세 가지입니다. 하나가 멈추거나 도구가 없어도 QA는 "오류"·"하지 않음"으로 적고 계속합니다.
  - 의존성: `osv-scanner`가 있으면 컨테이너에 설치된 패키지와 잠금 파일의 알려진 취약점을 찾습니다.
  - 정적: `semgrep`이 있으면 `backend/agents/qa_security_tests.py`가 Semgrep 결과를 참고해 Codex로 소스 코드를 검사합니다 (26항목).
  - 동적: 같은 실행기가 Codex와 Playwright로 QA 환경을 써 보며 인증·권한·입력·세션을 검사합니다 (26항목).
  - 정적·동적 검사에는 확정한 요구사항(기능, 제외 범위, 이용 권한, 데이터 규칙)을 함께 넘깁니다. 로그인처럼 일부러 뺀 것은 요구사항 원문을 인용해 "해당 없음"으로 적고, 인용문이 요구사항에 없으면 인정하지 않습니다. 요구사항에 없던 약점은 그대로 결함입니다.
  - Ubuntu 24.04 서버에서는 Codex가 소스 코드를 읽도록 `bubblewrap`을 설치하고, `apparmor-profiles` 패키지에 든 `bwrap-userns-restrict` 프로필을 `/etc/apparmor.d/`에 넣어 적용합니다. 없으면 정적 검사가 코드를 읽지 못합니다.

  정적·동적 검사는 `ORBIT_QA_SECURITY_TESTS=false`로 끕니다. QA 도구에는 Orbit의 토큰·키 환경 변수를 넘기지 않습니다.
- **결함이 나오면**: 결함(FAIL)마다 Orbit의 GitHub 연결(REST API)로 프로젝트 저장소에 이슈를 남기고, 개발 담당의 확인을 기다립니다(QA 결함 확인).
  같은 결함은 이슈 본문의 표시로 찾아 다시 만들지 않습니다. 개발 담당은 QA 화면에서 고칠 결함을 체크하고, 체크한 결함마다 의견을 적어 개발로 보냅니다.
  A03은 고른 결함의 이슈 본문과 의견만 받아 고치고, 고친 커밋은 A04와 A06을 다시 거칩니다. 하나도 고르지 않으면 고치지 않고 G4로 넘어갑니다.
  결함이 없으면 확인 없이 바로 G4로 갑니다. 배포 담당은 G4에서 결함 수, 이슈 링크, 보안 검사 상태와 개발 담당이 확인했는지를 보고 정합니다.
- **실패하면**: QA 환경이 뜨지 않거나 도구가 멈추면 실행이 실패로 멈추고, 개발 담당이 [다시 시도]를 누르면 A06부터 다시 합니다.
- **화면**: 단계 줄의 테스트와 배포 사이에 QA 화면이 있습니다. 결함 목록, 이슈 링크, 단계별 통과·실패 수, QA 보고서(PDF)를 보고, 결함 확인을 기다릴 때는 고칠 결함 체크와 의견 칸이 나옵니다. 배포 화면과 G4 승인 상세에도 결과가 나옵니다.
- **QA 브랜치와 다르게 정한 것**: 이슈는 `gh` 대신 Orbit의 GitHub 토큰으로 올립니다. `can_open_g4()`(결함 0건이어야 G4)와 2차 요구사항 확인은 쓰지 않습니다.
- **시간과 비용**: 1차 탐색, 정적, 동적 검사가 각각 최대 `ORBIT_QA_TIMEOUT`초(기본 30분)이고, Codex(OpenAI 계정)를 씁니다.

## 배포 이력

배포(A05)가 끝날 때마다 프로젝트별 배포 번호(v1, v2, …)를 올리고 `releases` 표에 남깁니다 (`services/releases.py`).

- 그때의 기획서 PDF(그 실행이 쓴 확정본), API 명세서 PDF(배포한 커밋의 `docs/API_명세서.pdf`), QA 보고서 PDF를 `data/releases/p{프로젝트}/v{번호}/`에 복사해 둡니다. 뒤에 기획서를 고쳐도 사본은 바뀌지 않습니다.
- `ORBIT_PUBLISH_BRANCHES`를 켜고 프로젝트 저장소가 있으면, 배포한 커밋에 태그 `v{번호}`와 GitHub 릴리스를 만들고 PDF를 붙입니다. GitHub이 파일 이름의 한글을 지우므로 영문 이름(`plan`, `api_spec`, `qa_report`)으로 올리고 한글 이름은 표시 이름으로 보입니다.
- Notion 게시를 켜면 프로젝트 아래 "배포 이력" 페이지에 배포마다 하위 페이지를 만들고 PDF를 붙입니다. "배포 기록" 페이지는 마지막 배포만 보여 줍니다. 날짜는 한국 시간입니다.
- 릴리스나 Notion 게시가 실패해도 배포는 완료 그대로이고, 실패는 `releases` 표와 로그에 남습니다.
- A03이 만드는 서비스는 SQLite 파일을 컨테이너의 `/app/data`에 둡니다. Orbit이 넣는 `docker-compose.yml`이 이 폴더를 이름 있는 볼륨으로 붙여, 다시 배포해 컨테이너가 바뀌어도 데이터가 남습니다. 테스트 환경(`orbit-test-p{번호}`)과 QA 환경(`orbit-qa-p{번호}`)의 볼륨은 따로입니다.

## 테스트

```bash
cd backend
```

```bash
pytest -q
```

테스트는 `.env`와 상관없이 임시 에이전트로 돕니다 (`backend/tests/conftest.py`).

에이전트 폴더 자체 테스트는 그 폴더 안에서 `--confcutdir .`를 붙여 돌립니다.
붙이지 않으면 pytest가 상위의 `backend/agents/__init__.py`를 먼저 불러와 `backend`가 import 경로 맨 앞에 오고,
에이전트의 `main.py` 대신 Orbit의 `main.py`가 잡힙니다.

```bash
cd backend/agents/code_agent
```

```bash
python -m pytest -q tests --confcutdir .
```

```bash
cd frontend
```

```bash
npm run build
```

## 문서와 다르게 정한 것 (팀 확인 필요)

아래는 지금 코드가 처음 문서(v2.0)와 다른 큰 줄기입니다. v2.3 문서에 이 내용을 반영했습니다.

- **화면 구조 (05)**: 왼쪽 메뉴와 대화·기획서 검토·실행 상태 화면 대신, 위쪽 줄과 여섯 단계 줄, 에이전트 화면 여섯 개를 씁니다. 승인도 승인 상세가 아니라 각 에이전트 화면에서 합니다.
- **기획 입력 (01, 02)**: 대화로 설명하는 대신 요구사항 명세서 txt를 올려 시작하고, 초안이 나온 뒤 대화로 다듬습니다.
- **테스트 실패 (01, 02)**: 개발과 테스트를 자동으로 반복하지 않고, 실패할 때마다 멈춰 사람이 고릅니다.
- **화면 설계 도구 (02, 04)**: Figma 작업은 Claude Code가 아니라 Codex가 합니다. 디자인 기준 CSS 올리기와 화면 수정 요청이 생겼습니다.
- **배포 (02, 04)**: A05가 같은 서버에서 Docker Compose로 띄웁니다 (`deploy_local`).
- **생성 프로젝트의 문서**: 생성 프로젝트의 `docs/`에는 API 명세서 PDF만 커밋합니다. 기획서·화면 계획·QA 보고서는 브랜치 게시를 켰을 때 에이전트별 브랜치의 `docs/`에 올라가고, 배포마다 배포 이력에 사본이 남습니다.
- **아직 없는 것**: Notion 일정 표, 뼈대 생성 단계, 배포된 주소에서 완료 조건을 다시 검사하는 E2E 검사.

06 데이터 모델에 아래 필드를 더했습니다 (06 4장: 필드가 더 필요하면 문서를 함께 고친다).

| 테이블 | 더한 것 | 이유 |
|---|---|---|
| auth_sessions (새 테이블) | 토큰 해시, 만료, 로그아웃 시각 | 07 7장의 토큰 로그인과 로그아웃 |
| agent_messages (새 테이블) | 프로젝트, 실행, 에이전트, 보낸 사람, 내용 | 에이전트 화면의 대화 |
| test_results | reason (실패·미실행 이유, 500자까지) | A04가 남긴 실패 이유를 검사 화면과 A03 수정 요청에 함께 보여 준다 |
| test_overrides (새 테이블) | 실행, 완료 조건, 커밋, 바꾼 사람, 이유 | 실패했거나 돌지 않은 필수 조건을 사람이 직접 확인해 통과로 바꾼 기록 |
| qa_reviews (새 테이블) | 실행, 커밋, 정한 사람, 개발로 보낸 결함과 의견(picks) | QA 결함을 개발 담당이 보고 정한 기록 (비면 고치지 않고 G4로 넘김) |
| notion_pages (새 테이블) | 프로젝트, 문서 종류, Notion 페이지 ID와 주소 | 문서마다 페이지 하나를 만들고 그 뒤로는 내용을 바꾼다 (02 4.6) |
| releases (새 테이블) | 프로젝트, 실행, 배포 번호, 커밋, 배포 주소, 기획서·API 명세서 번호, QA 요약, 첨부 파일, GitHub 릴리스 주소와 오류 | 배포마다 번호와 그때의 문서를 남긴다 (위 "배포 이력") |
| users | `github_login` | 프로젝트 저장소의 협력자로 초대한다 |
| projects | `repository` | 프로젝트마다 만든 GitHub 저장소 |
| questions | `required`, 상태 `dropped` | 필수 질문만 G1을 막는다. 다시 정리했더니 더 묻지 않게 된 질문을 닫는다 |
| approval_requests | `detail` | 승인 상세 화면의 G2·G3·G4 내용 |
| change_requests | `source_message_id` | 추적 경로 5 (변경 요청 → 원문 메시지) |
| runs | `candidate_sha`, `failure`, `waiting_input` | 후보 커밋(G3·A04 대상), 실패 이유, 범위 확인·QA 결함 확인 대기 내용 |
| run_steps | `links` | 단계별 산출물 링크 |
| notifications | 상태 `pending`, `payload`, `attempts`, `next_try_at`, `last_error`, `sent_at` | 알림을 먼저 쌓아 두고 따로 보내며, 실패하면 간격을 두고 다시 보낸다 (04 7.5) |

- 오류 응답은 FastAPI 기본 모양 `{"detail": "메시지"}`입니다 (07 명세의 `{error: {code, message}}` 대신).
- API는 문서의 28개에서 45개로 늘었습니다. 늘어난 것은 에이전트 화면 조회, 명세서 파일 올리기, 기획서 PDF, A03 수정 요청, A04 질문·다시 검사·통과 처리·확정, QA 보고서와 결함 확인, 범위 확인, Slack 다시 알리기, CSS 올리기, 화면 그림과 코드 보기입니다 (코드 보기는 지금 화면에서 쓰지 않습니다).
- Slack 알림과 Notion 게시는 `services/notify.py`가 `notifications`에 쌓고, 서버의 백그라운드 작업자가 MCP로 보냅니다.
  `.env`의 `ORBIT_NOTIFY_ENABLED=true`일 때만 실제로 보냅니다. 연결 확인: `python scripts/slack_check.py`, `python scripts/notion_check.py`
- Notion은 프로젝트 페이지 아래에 기획서와 완료 조건, 기술 명세, 검사 결과, 배포 기록 페이지를 하나씩 두고 내용을 바꿔 갑니다. 배포 이력 페이지에는 배포마다 하위 페이지가 쌓입니다.
  일정 데이터베이스(02 4.6 일정 표)는 아직 없습니다.
