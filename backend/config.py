"""서버 설정. 값은 .env 파일이나 환경 변수로 바꾼다 (.env.example 참고)."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent  # backend 폴더
REPO_ROOT = BASE_DIR.parent

load_dotenv(REPO_ROOT / ".env")

# DB 파일과 산출물(기획서, 화면 계획 등) 파일을 두는 곳
DATA_DIR = Path(os.getenv("ORBIT_DATA_DIR", REPO_ROOT / "data"))
DB_PATH = Path(os.getenv("ORBIT_DB_PATH", DATA_DIR / "orbit.db"))

# 로그인 유지 시간
TOKEN_HOURS = int(os.getenv("ORBIT_TOKEN_HOURS", "12"))

# 화면 주소 (CORS 허용)
CORS_ORIGINS = os.getenv("ORBIT_CORS_ORIGINS", "http://localhost:5173").split(",")

# 테스트 실패 → 다시 개발을 몇 번까지 반복할지
FIX_RETRY_LIMIT = int(os.getenv("ORBIT_FIX_RETRY_LIMIT", "5"))

# -- workspace 서버 --
# 생성 프로젝트의 작업 공간 폴더 (프로젝트마다 GitHub 저장소 이름, 저장소가 없으면 p{id} 폴더)
WORKSPACE_ROOT = Path(os.getenv("ORBIT_WORKSPACE_ROOT", DATA_DIR / "projects"))

# workspace 서버 주소 (에이전트가 여기로 접속)
WORKSPACE_HOST = os.getenv("ORBIT_WORKSPACE_HOST", "127.0.0.1")
WORKSPACE_PORT = int(os.getenv("ORBIT_WORKSPACE_PORT", "8100"))
WORKSPACE_URL = f"http://{WORKSPACE_HOST}:{WORKSPACE_PORT}/mcp"

# 명령 하나의 실행 시간 한도(초)와 돌려줄 출력 길이 지정
COMMAND_TIMEOUT = int(os.getenv("ORBIT_COMMAND_TIMEOUT", "600"))
OUTPUT_LIMIT = 8000

# 허용 명령 목록
ALLOWED_COMMANDS = [
    ["npm", "install"],
    ["npm", "run", "build"],
    ["pip", "install", "-r", "requirements.txt"],
    ["make", "test"],
    # docker compose build는 뺀다: 컨테이너 안에서 실행하려면 docker 권한이 필요해 격리가 깨진다.
    # 이미지 빌드는 deploy_local이 compose 파일을 검사한 뒤에 한다.
]

# True면 생성된 코드의 명령을 명령마다 새 컨테이너에서 실행하고(workspace_server/sandbox.py),
# 배포 전에 docker-compose.yml을 검사한다. 서버에서는 꼭 true. False면 폴더에서 바로 실행(개발용)
USE_CONTAINER = os.getenv("ORBIT_USE_CONTAINER", "false") == "true"

# A01 기획 에이전트: "stub"(임시, 기본) 또는 "planning_agent"(저장소의 planning_agent, OPENAI_API_KEY 사용. 모델은 gpt-6-luna)
A01_AGENT = os.getenv("ORBIT_A01_AGENT", "stub")
SANDBOX_IMAGE = os.getenv("ORBIT_SANDBOX_IMAGE", "orbit-runner:2")
SANDBOX_USER = os.getenv("ORBIT_SANDBOX_USER", "1000:1000")  # 서버 사용자(jeongkeun)의 uid:gid
SANDBOX_MEMORY = os.getenv("ORBIT_SANDBOX_MEMORY", "2g")
SANDBOX_CPUS = os.getenv("ORBIT_SANDBOX_CPUS", "2")

# A02 디자인 에이전트:
A02_AGENT = os.getenv("ORBIT_A02_AGENT", "stub")

# A03 개발 에이전트
A03_AGENT = os.getenv("ORBIT_A03_AGENT", "stub")
A03_DEFAULT_STACK = os.getenv("ORBIT_A03_STACK", "화면: React (Vite)\n서버: FastAPI (Python)\n데이터: SQLite")

# A04 테스트 에이전트: "stub"(임시, 기본) 또는 "test_agent"(저장소의 A04). 배포 전 검사만 실제로 한다
A04_AGENT = os.getenv("ORBIT_A04_AGENT", "stub")
# A04가 쓰는 모델 제공자: "anthropic"(Claude, ANTHROPIC_API_KEY) 또는 "google_genai"(Gemini, GOOGLE_API_KEY)
A04_PROVIDER = os.getenv("ORBIT_A04_PROVIDER", "anthropic").strip().lower()
A04_USE_CONTAINER = os.getenv("ORBIT_A04_USE_CONTAINER", "false") == "true"

# A05 배포 에이전트: "stub"(임시, 기본) 또는 "deployer"(실제 GitHub 게시 + 테스트 환경 배포)
A05_AGENT = os.getenv("ORBIT_A05_AGENT", "stub")

# A06 QA 에이전트: "stub"(임시, 기본) 또는 "qa_agent"(저장소의 qa_agent. Codex CLI 로그인과 Playwright MCP 필요)
# A04를 통과한 커밋을 QA 전용 Docker 환경에 띄워 검사하고, 결함은 프로젝트 저장소에 GitHub 이슈로 남긴 뒤 G4로 넘어간다
A06_AGENT = os.getenv("ORBIT_A06_AGENT", "stub")
# QA 환경 주소: http://{QA_HOST}:{QA_PORT_BASE + 프로젝트 번호}. 배포 주소(DEPLOY_PORT_BASE)와 겹치지 않게 한다
QA_PORT_BASE = int(os.getenv("ORBIT_QA_PORT_BASE", "9500"))
# QA 환경은 같은 서버의 A06만 연다. 비우면 DEPLOY_HOST를 쓴다.
# DEPLOY_HOST가 공개 도메인이고 방화벽이 QA 포트를 막는 서버에서는 127.0.0.1로 둔다
QA_HOST = os.getenv("ORBIT_QA_HOST", "").strip()
# QA 검사 하나(1차 탐색, 정적 보안, 동적 보안)마다의 제한 시간(초)
QA_TIMEOUT = int(os.getenv("ORBIT_QA_TIMEOUT", "1800"))
# QA의 정적·동적 보안 검사. false면 1차 탐색과 의존성 검사만 한다 (시간과 Codex 사용량을 줄일 때)
QA_SECURITY_TESTS = os.getenv("ORBIT_QA_SECURITY_TESTS", "true").strip().lower() != "false"

# -- 게시와 배포 대상 (04 6장, 7.3) --
# 생성 서비스를 올릴 GitHub 테스트 저장소 "owner/name". 비어 있으면 게시(push)를 막는다
DEPLOY_REPOSITORY = os.getenv("ORBIT_DEPLOY_REPOSITORY", "")
# 올릴 브랜치. {project_id}가 프로젝트 번호로 바뀐다 (프로젝트끼리 브랜치를 덮어쓰지 않게)
DEPLOY_BRANCH = os.getenv("ORBIT_DEPLOY_BRANCH", "release/p{project_id}")
DEPLOY_ENVIRONMENT = os.getenv("ORBIT_DEPLOY_ENVIRONMENT", "test")
# 테스트 환경 주소: http://{DEPLOY_HOST}:{DEPLOY_PORT_BASE + 프로젝트 번호}
DEPLOY_HOST = os.getenv("ORBIT_DEPLOY_HOST", "localhost")
DEPLOY_PORT_BASE = int(os.getenv("ORBIT_DEPLOY_PORT_BASE", "9000"))
# A05가 띄운 뒤 첫 화면과 /version이 응답하기를 기다리는 최대 시간(초)
DEPLOY_CHECK_SECONDS = int(os.getenv("ORBIT_DEPLOY_CHECK_SECONDS", "90"))
# push를 허용할 저장소 목록 (쉼표로 구분). 비우면 DEPLOY_REPOSITORY 하나만 허용
ALLOWED_REPOSITORIES = [r.strip() for r in os.getenv("ORBIT_ALLOWED_REPOSITORIES", DEPLOY_REPOSITORY).split(",") if r.strip()]
# 배포할 커밋을 꺼내 둘 폴더 (프로젝트마다 p{id}). 작업 공간과 따로 둬서 개발 중인 파일과 섞이지 않게 한다
DEPLOY_ROOT = Path(os.getenv("ORBIT_DEPLOY_ROOT", DATA_DIR / "deployments"))

# True면 제어기가 작업 공간의 실제 기록을 확인한다: G3는 git으로 바뀐 파일을 비교하고, A05는 git_push 기록을 확인한다.
# 실제 A03 에이전트가 workspace 서버로 커밋을 만들 때 켠다.
# 임시 에이전트는 커밋을 만들지 않으므로 기본값은 false (A03이 돌려준 out_of_plan을 쓴다)
USE_WORKSPACE = os.getenv("ORBIT_USE_WORKSPACE", "false") == "true"

# -- Slack 알림 (02 4.7, 04 7.5) --
# true면 쌓인 알림을 실제로 보낸다. false면 쌓기만 한다 (테스트, 토큰 준비 전)
NOTIFY_ENABLED = os.getenv("ORBIT_NOTIFY_ENABLED", "false") == "true"

# 알림 메시지의 링크가 가리킬 화면 주소
APP_URL = os.getenv("ORBIT_APP_URL", "http://localhost:5173")

# 토큰과 ID는 .env에서만 읽는다. DB, 로그, LLM 입력에 넣지 않는다 (04 2장)
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")
SLACK_TEAM_ID = os.getenv("SLACK_TEAM_ID", "")
# 프로젝트 알림 채널. 비우면 개인 메시지만 보낸다 (봇을 채널에 초대해야 한다)
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID", "")

# -- Notion 게시 (02 4.6, 04 7.4) --
# 내부 통합(Internal integration) 토큰과, 그 통합에 공유한 게시용 상위 페이지(주소나 ID)
# 둘 다 있을 때만 게시할 문서를 쌓는다. 보내기는 NOTIFY_ENABLED를 따른다
NOTION_TOKEN = os.getenv("NOTION_TOKEN", "")
NOTION_PARENT_PAGE = os.getenv("NOTION_PARENT_PAGE", "")


def notion_on() -> bool:
    return bool(NOTION_TOKEN and NOTION_PARENT_PAGE)


# 알림 보내기: 몇 초마다 확인할지, 몇 번까지 다시 보낼지, 첫 재시도까지 몇 초 기다릴지 (두 배씩 늘어난다)
NOTIFY_INTERVAL = int(os.getenv("ORBIT_NOTIFY_INTERVAL", "10"))
NOTIFY_MAX_ATTEMPTS = 5
NOTIFY_RETRY_SECONDS = 30


# -- GitHub : 게시한 커밋 확인용. 읽기 전용 토큰 --
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
# push 전용 토큰 (비우면 GITHUB_TOKEN 사용). 대상 저장소에 Contents 쓰기 권한이 있어야 한다
GITHUB_PUSH_TOKEN = os.getenv("GITHUB_PUSH_TOKEN", "")
# true면 새 프로젝트를 만들 때 GitHub에 그 프로젝트의 저장소를 만든다 (토큰 주인 계정 아래).
# 개발 PC와 테스트에서 실제 저장소가 생기지 않게 기본은 false
CREATE_REPOSITORY = os.getenv("ORBIT_CREATE_REPOSITORY", "false") == "true"
REPOSITORY_PRIVATE = os.getenv("ORBIT_REPOSITORY_PRIVATE", "false") == "true"  # 기본은 공개 저장소
GITHUB_MCP_URL = os.getenv("GITHUB_MCP_URL", "https://api.githubcopilot.com/mcp/")


# -- 에이전트 작업자 --
AGENT_WORKERS = int(os.getenv("ORBIT_AGENT_WORKERS", "2")) # 동시에 일하는 실행 수
AGENT_SWEEP_SECONDS = int(os.getenv("ORBIT_AGENT_SWEEP_SECONDS", "15"))
AGENT_INLINE = os.getenv("ORBIT_AGENT_INLINE", "false") == "true" # 테스트 용

# -- Figma 화면 그림 --
# 읽기 전용 토큰(파일 내용 읽기). 비우면 화면에서 그림 대신 Figma 미리보기를 보인다
FIGMA_TOKEN = os.getenv("FIGMA_TOKEN", "")


# true면 에이전트가 끝날 때마다 결과물을 GitHub 브랜치에 올린다.
PUBLISH_BRANCHES = os.getenv("ORBIT_PUBLISH_BRANCHES", "false") == "true"
# true면 배포까지 끝난 뒤 연 PR을 기본 브랜치(main)에 바로 병합한다 (G4 배포 승인을 병합 승인으로 본다)
AUTO_MERGE_PRS = os.getenv("ORBIT_AUTO_MERGE_PRS", "false") == "true"
