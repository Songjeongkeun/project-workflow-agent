<h1 align="center">Orbit</h1>

<p align="center">
  <strong>기획부터 배포까지, 여섯 AI 에이전트가 개발을 돕는 서비스</strong><br>
  요구사항을 올리면 에이전트가 기획서와 화면을 만들고 개발과 검사를 진행합니다.<br>
  담당자는 단계별 결과를 검토하고 이번 배포에 반영할 수정 사항을 직접 고릅니다.
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="LangGraph" src="https://img.shields.io/badge/LangGraph-1C3C3C?style=flat-square&logo=langgraph&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white">
  <img alt="React" src="https://img.shields.io/badge/React-20232A?style=flat-square&logo=react&logoColor=61DAFB">
  <img alt="SQLite" src="https://img.shields.io/badge/SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white">
  <img alt="Docker" src="https://img.shields.io/badge/Docker-2496ED?style=flat-square&logo=docker&logoColor=white">
</p>

<p align="center">
  <a href="#개발-흐름">개발 흐름</a> · <a href="#로컬-데모">로컬 데모</a> · <a href="./docs/Orbit_코드_안내서.pdf">코드 안내서</a>
</p>

## 개발 흐름

```mermaid
flowchart LR
    P[기획] -->|기획서 확정| S[화면 설계]
    S -->|화면 승인| D[개발]
    D --> T[테스트] --> Q[QA]
    Q -->|수정 요청| D
    Q -->|배포 승인| R[배포]
```

예를 들어 회의실 예약 서비스에서 QA가 **중복 예약 오류**와 **버튼 정렬 문제**를 함께 발견했다고 가정해 보겠습니다. 담당자가 중복 예약 오류만 선택하고 수정 의견을 남기면, 개발 에이전트는 해당 부분을 고칩니다. 수정한 코드는 테스트와 QA를 다시 거치고, 추가로 고칠 항목이 없으면 배포 승인을 요청합니다.

| 단계 | 에이전트가 하는 일 | 담당자의 역할 |
| --- | --- | --- |
| 기획 · 화면 설계 | 요구사항을 바탕으로 기획서와 화면 시안을 만듭니다. | 대화로 기획서를 다듬고, 수정할 화면을 골라 의견을 남깁니다. |
| 개발 · 테스트 | 승인된 설계에 맞춰 코드를 작성하고 완료 조건을 검사합니다. | 테스트가 실패하면 원인을 확인하고 개발 단계로 되돌릴 수 있습니다. |
| QA · 배포 | 실제 화면을 점검하고, 배포 후 서비스가 응답하는지 확인합니다. | 이번에 수정할 결함을 고르고 최종 배포를 승인합니다. |

## 설계와 구현

- **승인 후 이어서 실행** · [LangGraph 실행 제어기](./backend/services/controller.py)는 승인 요청을 남기고 실행을 종료합니다. 담당자가 결정을 내리면 SQLite에 저장된 단계와 승인 결과를 읽어 다음 작업을 시작합니다.
- **도구 사용 권한** · [MCP 작업 서버](./backend/workspace_server/guards.py)를 사용할 때는 에이전트별로 호출할 수 있는 도구를 제한합니다. 배포 에이전트는 승인을 받은 뒤에만 코드를 푸시하거나 로컬에 배포할 수 있습니다.
- **배포 이력** · [배포 기록](./backend/services/releases.py)에 버전별 기획서, API 명세서, QA 보고서 사본을 보관합니다. 이후 기획서가 바뀌어도 배포 당시의 기준을 확인할 수 있습니다.

## 로컬 데모

**Python 3.12 · Node.js 20 이상**이 필요합니다. 기본 설정에서는 모의 에이전트가 미리 준비된 결과를 반환합니다. API 키 없이 승인 흐름을 확인할 수 있으며, 실제 코드를 생성하거나 서비스를 배포하지 않습니다.

**1. 백엔드** · 저장소 루트에서 실행합니다. 데모 계정은 로컬에서만 사용하세요.

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python seed_demo.py
python -m uvicorn main:app --reload
```

Windows PowerShell에서는 `source .venv/bin/activate` 대신 `.\.venv\Scripts\Activate.ps1`을 실행합니다.

**2. 프런트엔드** · 새 터미널을 열고 저장소 루트에서 실행합니다.

```bash
cd frontend
npm install
npm run dev
```

**3. 회의실 예약 예제**

1. [로컬 화면](http://localhost:5173)에서 [데모 계정](./backend/seed_demo.py)의 아이디와 `DEMO_PASSWORD` 값으로 로그인합니다.
2. **회의실 예약** 프로젝트를 열고 [요구사항 양식](./frontend/src/pages/agent/requirements-form.txt)을 작성해 업로드합니다.
3. 기획 에이전트의 질문에 답하고 기획서와 화면을 차례로 승인합니다.
4. 기본 데모에서는 QA 결함이 없어 바로 배포 승인을 요청합니다. 승인 후 **실행 기록**에서 단계별 검사 결과와 승인 이력을 확인합니다.

<details>
<summary>실제 에이전트와 외부 서비스 연결</summary>

저장소 루트의 [환경 변수 예시](./.env.example)를 `.env`로 복사한 뒤 필요한 단계만 활성화합니다. 나머지는 `stub`으로 두면 됩니다. API 키와 토큰은 저장소에 커밋하지 마세요.

| 단계 | 환경 변수 | 활성화 값 |
| --- | --- | --- |
| 기획 | `ORBIT_A01_AGENT` | `planning_agent` |
| 화면 설계 | `ORBIT_A02_AGENT` | `design_agent` |
| 개발 | `ORBIT_A03_AGENT` | `code_agent` |
| 테스트 | `ORBIT_A04_AGENT` | `test_agent` |
| QA | `ORBIT_A06_AGENT` | `qa_agent` |
| 배포 | `ORBIT_A05_AGENT` | `deployer` |

단계별 API 키, Figma 연동, Docker 등 필요한 환경은 [서버 및 배포 가이드](./04_내부_서버_및_배포_가이드_v2.3.docx)와 [서버 설정](./backend/config.py)을 참고하세요. `ORBIT_USE_WORKSPACE=true`라면 백엔드 가상환경에서 `python -m workspace_server`를 별도로 실행합니다.

</details>

<details>
<summary>테스트 및 빌드</summary>

백엔드 가상환경을 활성화한 상태에서 저장소 루트 기준으로 실행합니다. 백엔드 테스트는 모의 에이전트를 사용합니다.

```bash
cd backend
python -m pytest -q tests
cd ../frontend
npm run build
```

실행 중인 서버의 API는 [FastAPI 문서](http://127.0.0.1:8000/docs)에서 확인할 수 있습니다.

</details>

## 코드와 문서

| 위치 | 내용 |
| --- | --- |
| [에이전트](./backend/agents/) | 단계별 구현과 입출력 형식, 모의 에이전트 |
| [실행 관리](./backend/services/) | 승인, 작업 재개, 변경 요청, 배포 이력 |
| [에이전트 화면](./frontend/src/pages/agent/) | 기획부터 배포까지 단계별 작업 및 검토 화면 |

[기능 명세서](./02_기능_명세서_v2.3.docx) · [화면 설계](./05_화면_계획_v2.3.docx) · [데이터 모델](./06_데이터_모델_v2.3.docx) · [API 명세](./07_API_명세_v2.3.docx)
