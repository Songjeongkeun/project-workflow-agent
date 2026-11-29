# A02 Design Agent

A01에서 확정한 기획서 JSON을 기반으로 화면 계획을 생성·검증하고, Codex App Server와 Figma MCP를 통해 편집 가능한 Figma 디자인을 생성 및 수정합니다. 화면 계획 JSON에 Figma 참조 정보를 저장하여 A03 개발 에이전트에 전달합니다.

## 주요 기능

- Claude API 기반 화면 계획 생성 및 Pydantic 구조 검증
- 출시 범위, 화면 ID, UI 요소, 상태 및 화면 이동 관계 검증
- 지원 플랫폼에 따른 Figma 디자인 생성
- 프로젝트 ID 기반 Figma 파일 관리 및 기존 프레임 수정
- 화면별 Figma 디자인 컨텍스트 추출

## 프로젝트 구조

```text
design_agent/
├── main.py               # 화면 계획 생성 및 저장
├── schemas.py            # 입력·출력 데이터 모델
├── llm_client.py         # Claude API 호출 및 프롬프트
├── validator.py          # 화면 계획 검증
├── figma_prompt.py       # Figma 작업 프롬프트
├── figma_runner.py       # Figma 생성·수정 및 참조 저장
├── codex_app_server.py   # Codex 통신 및 사용자 승인 처리
├── design_exporter.py    # 디자인 컨텍스트 추출
├── requirements.txt
└── .env.example
```

## 실행 환경 및 설치

- Python 3.11 이상 권장, Node.js/npm, Codex CLI
- Claude API 키 및 사용 가능한 모델
- Codex 로그인, Figma MCP OAuth 인증 및 Figma 편집 권한

저장소를 내려받은 후 `design_agent` 폴더에서 실행합니다.

**Windows CMD**

```cmd
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
copy .env.example .env
```

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

`.env`에 실제 API 키와 사용 가능한 Claude 모델 ID를 설정합니다.

```dotenv
ANTHROPIC_API_KEY=your_anthropic_api_key
ANTHROPIC_MODEL=claude-sonnet-5-5
```

Codex 및 Figma MCP 설정:

```bash
npm install -g @openai/codex
codex login
codex mcp add figma --url https://mcp.figma.com/mcp
codex mcp login figma
codex mcp list
```

이미 등록된 MCP는 다시 추가하지 않아도 됩니다. 실제 API 키와 인증 정보는 Git에 커밋하지 않습니다.

## 실행 방법

### 1. D01 — 화면 계획 생성

A01 기획서 JSON을 `data/planning.json`에 준비합니다.

```bash
python main.py data/planning.json --project-id P001
```

출력: `planning_UI.json`

기획서에 프로젝트 ID가 포함되어 있다면 `--project-id`를 생략할 수 있습니다. 양쪽에 ID가 있다면 일치해야 합니다.

### 2. D02 — Figma 디자인 생성 및 수정

```bash
python figma_runner.py planning_UI.json
```

최초 실행 시 새 Figma Design 파일 생성을 요청하고, 이후 동일한 프로젝트 ID로 실행하면 기존 파일과 화면 참조를 재사용합니다. MCP에서 신규 파일 생성을 지원하지 않거나 권한이 부족하면 실패할 수 있습니다.

기존 Figma 파일을 최초 등록하려면:

```bash
python figma_runner.py planning_UI.json --figma-url "https://www.figma.com/design/FILE_KEY"
```

작업 중 승인 요청이 나타나면 내용을 확인한 후 승인합니다. 성공하면 `planning_UI.json`의 `design_ref`가 갱신됩니다.

### 3. 디자인 컨텍스트 추출

```bash
python design_exporter.py planning_UI.json
```

출력: `design_context/planning_UI/SCR-001.txt` 등 화면별 구현 참고 자료

## A03 전달 데이터

핵심 전달 파일은 Figma 참조 정보가 포함된 `planning_UI.json`입니다.

| 필드 | 설명 |
| --- | --- |
| `project_id` | 프로젝트 식별자 |
| `supported_platforms` | 지원 플랫폼 |
| `screens` | 화면 목록 |
| `screen_id`, `name` | 화면 식별자 및 이름 |
| `related_features` | 연결된 출시 기능 ID |
| `elements` | UI 요소, 문구, 상태, 행동 및 적용 조건(`condition`) |
| `states` | 기본 및 예외 상태 |
| `next_screens` | 화면 이동 관계 |
| `design_ref` | Figma 프레임 URL 및 노드 ID |

A03는 원본 A01 기획서와 화면 계획 JSON을 기준으로 개발하며, 필요한 경우 화면별 디자인 컨텍스트 TXT를 참고합니다.

## 실행 및 관리 시 주의사항

- 서로 다른 프로젝트에는 서로 다른 프로젝트 ID와 산출물 파일명을 사용합니다.
- `figma_projects/`의 프로젝트별 `registry.json`은 기존 디자인 수정에 필요한 기록이므로 유지합니다. 이전 파일명 기반 기록은 확인 후 이전해야 합니다.
- 각 단계의 종료 코드가 0일 때만 다음 단계로 진행합니다. 실패 시 Figma에 일부 변경이 남을 수 있으므로 재실행 전 확인합니다.
- Python 검증은 화면 계획의 구조와 참조 관계를 확인합니다. 실제 디자인 검증은 MCP 조회 결과에 의존하며, 프로토타입 및 백엔드 동작을 보장하지 않습니다.
- Windows에서 신규 생성, 기존 화면 수정 및 컨텍스트 추출을 테스트했습니다. macOS/Linux 및 전체 에이전트 통합은 별도 검증이 필요합니다.
