<h1 align="center">Orbit</h1>

<p align="center">
  <strong>멀티 에이전트 기반 소프트웨어 개발 자동화 서비스</strong>
</p>

<p align="center">
  Orbit은 여섯 개의 AI 에이전트가 협업하여 기획부터 배포까지 소프트웨어 개발 과정을 자동화하는 서비스입니다.</br>
사용자는 주요 단계에서 결과를 검토하고, 다음 단계로 진행하거나 수정을 요청할 수 있습니다.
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
  <a href="#시연-화면">시연 화면</a> · <a href="#개발-흐름">개발 흐름</a> · <a href="#설계-과정에서-고민한-점">설계 과정에서 고민한 점</a> · <a href="./docs/Orbit_코드_안내서.pdf">코드 안내서</a>
</p>

## 시연 화면

Orbit으로 사내 **분실물센터**를 만든 과정입니다. 기획서와 화면 시안을 검토하고, QA에서 발견한 모바일 화면 잘림 문제를 배포 전에 수정할지 결정합니다.

| 01. 기획서 검토 | 02. 화면 설계안 검토 |
| :---: | :---: |
| [![분실물 등록과 반환 조건을 정리한 기획서](./docs/screenshots/planning.png)](./docs/screenshots/planning.png) | [![분실물 목록 시안과 화면별 수정 요청 창](./docs/screenshots/design.png)](./docs/screenshots/design.png) |
| **03. QA 결과와 수정 항목 선택** | **04. 완성된 분실물센터** |
| [![모바일에서 안내 문구가 잘리는 문제와 수정 항목 선택 화면](./docs/screenshots/qa-review.png)](./docs/screenshots/qa-review.png) | [![분실물을 검색하고 주인에게 돌려준 기록을 남기는 서비스](./docs/screenshots/lost-and-found.png)](./docs/screenshots/lost-and-found.png) |

## 주요 기능

| 기능 | 서비스에서 할 수 있는 일 |
| --- | --- |
| 기획서 작성과 화면 검토 | 요구사항을 올리고 대화로 기획서를 다듬습니다. 화면 시안은 수정이 필요한 화면만 골라 다시 요청할 수 있습니다. |
| 진행 상황 확인 | 현재 작업 중인 에이전트와 승인 대상을 확인하고, 실행 기록에서 단계별 검사 결과와 승인 이력을 조회합니다. |
| 테스트와 QA | 코드가 기획서의 완료 조건을 충족하는지 검사하고, 실제 화면에서 발견한 문제와 보안 검사 결과를 확인합니다. |
| 배포 이력 관리 | 배포 후 서비스 응답을 확인하고, 버전별로 당시의 기획서와 API 명세서, QA 보고서를 함께 보관합니다. |

## 개발 흐름

```mermaid
flowchart LR
    P[기획] -->|기획서 확정| S[화면 설계]
    S -->|화면 승인| D[개발]
    D --> T[테스트] --> Q[QA]
    Q -->|수정 요청| D
    Q -->|배포 승인| R[배포]
```

LangGraph를 활용해 여섯 개의 AI 에이전트의 실행 순서와 상태를 관리합니다. 사용자 승인이나 테스트 결과에 따라 다음 단계로 진행하거나 이전 단계로 돌아가 작업을 다시 수행합니다.

## 설계 과정에서 고민한 점

### 담당자가 나중에 승인해도 작업을 이어갈 수 있을까?

승인까지 얼마나 걸릴지 알 수 없어, 응답을 기다리는 동안 작업을 계속 실행하지 않습니다. 승인 요청을 만들 때 현재 단계를 SQLite에 저장하고 실행을 종료합니다. 담당자가 승인하면 저장된 지점에서 이어가고, 화면을 반려하면 설계 단계로 돌아갑니다.

[실행 제어기](./backend/services/controller.py) · [승인 처리](./backend/services/approvals.py)

### QA에서 발견한 문제를 모두 자동으로 고쳐야 할까?

어떤 결함을 이번 배포 전에 고칠지는 담당자가 판단합니다. 항목을 고르고 의견을 남기면 개발 에이전트는 선택한 항목만 수정합니다. 수정한 코드는 테스트와 QA를 다시 거칩니다. 지금 고칠 항목이 없다면 바로 배포 승인을 요청합니다.

[결함 검토 화면](./frontend/src/pages/agent/QaPage.jsx) · [선택한 항목과 의견이 전달되는지 확인하는 테스트](./backend/tests/test_api.py#L913)

### 검토한 코드가 그대로 배포되는지 어떻게 확인할까?

테스트와 QA가 서로 다른 커밋을 검사했다면 배포 단계로 넘어가지 않습니다. MCP 작업 서버에서는 배포 에이전트만 코드 푸시와 로컬 배포를 요청할 수 있고, 승인된 커밋을 기준으로 배포합니다. 실행 기록이 승인 내용과 맞지 않아 멈춘 경우에는 재시도해도 먼저 승인을 다시 받습니다.

[도구별 권한](./backend/workspace_server/guards.py) · [승인된 커밋 배포 테스트](./backend/tests/test_workspace.py#L131) · [재승인 테스트](./backend/tests/test_api.py#L1132)

## 기술 스택

| 구분 | 기술 | 활용 |
| --- | --- | --- |
| 에이전트 | LangGraph | 단계별 실행 순서와 승인·반려에 따른 분기 관리 |
| 언어 모델 | OpenAI, Claude, Gemini | 기획은 OpenAI, 화면 설계와 개발은 Claude, 테스트는 Claude 또는 Gemini |
| 백엔드 | Python, FastAPI, SQLite | API 제공, 백그라운드 작업 처리, 실행 상태와 승인 이력 저장 |
| 프런트엔드 | React, Vite | 단계별 작업 화면, 산출물 검토 및 수정 요청 |
| 실행 환경 | Docker, AWS Lightsail | 생성한 서비스의 테스트·배포 환경 분리 및 Orbit 서버 운영 |
| 도구 연동 | MCP, GitHub, Slack, Notion | 작업 권한 관리, 브랜치 게시, 알림 및 배포 기록 공유 |

## 팀원별 역할

| 팀원 | 주요 기여 |
| --- | --- |
| [@Songjeongkeun](https://github.com/Songjeongkeun) | LangGraph 실행 제어, 에이전트 연동, MCP 권한 관리, 검토·배포 화면 |
| [@YsuY](https://github.com/YsuY) | 기획 에이전트의 요구사항 검증과 추가 질문 생성 |
| [@yasd5](https://github.com/yasd5) | 화면 설계 에이전트의 Figma 시안 생성·수정, QA 탐색·보안 검사 |
| [@JuYoung710](https://github.com/JuYoung710) | 개발 에이전트의 코드 생성과 대화 기반 수정 |
| [@Shim-HyoungJoon](https://github.com/Shim-HyoungJoon) | 배포 전 테스트 에이전트와 QA 에이전트 개발 |

## 관련 문서

- **기획과 화면** · [프로젝트 기획서](./01_프로젝트_기획서_v2.3.docx) · [기능 명세서](./02_기능_명세서_v2.3.docx) · [화면 설계서](./05_화면_계획_v2.3.docx)
- **구조와 구현** · [코드 안내서 (PDF)](./docs/Orbit_코드_안내서.pdf) · [데이터 모델](./06_데이터_모델_v2.3.docx) · [API 명세서](./07_API_명세_v2.3.docx)
- **운영** · [서버 및 배포 가이드](./04_내부_서버_및_배포_가이드_v2.3.docx)
